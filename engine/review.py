"""Pre-commit review stamps and the review ledger, read by the git hook and the Claude Code hook.

A stamp is .harness/reviews/<fingerprint>.json, where the fingerprint is the sha256 of
`git diff --cached --binary --no-color --no-ext-diff --no-textconv`. /precommit (in a session)
or `harness review` (from a terminal) runs the qc-analyst and security-reviewer agents on the
staged changes and writes it.

Every open critical or high finding the engine sees in a valid stamp goes into the review
ledger, a file in the git folder (ai-dotfiles-review-ledger.json next to the objects, shared by
every worktree), where nothing in the working tree can reach it. A finding blocks a commit of
exactly the changes its stamp reviewed, and, while it stays open in the ledger, any commit that
stages its file or its flagged content under another name. It stays open until a newer review
of other changes covers its file (the engine records which files a review covered when it sees
the stamp for the index it checks) or the owner accepts it with `harness review --accept ID` in
a terminal. Editing or deleting the stamp, moving .harness away or adding a .harness-skip
therefore lifts nothing. A missing, stale or malformed stamp with nothing open is a warning.

Every git call here reads objects and the index, never the working tree, except the
temporary index the Claude Code hook builds for a commit that stages as it goes (a `git add`
earlier in the same command, `-a`, or paths), and the working-tree check for a command the
hook cannot read in advance. There it runs what git itself would run, and only when the
repository's own config names no filter program.
"""
from __future__ import annotations

import calendar
import datetime
import hashlib
import importlib.machinery
import importlib.util
import itertools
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
import unicodedata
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
# The review ledger, in the repository's common git folder.
LEDGER = "ai-dotfiles-review-ledger.json"
LEDGER_STATUSES = ("open", "accepted", "cleared")
LEDGER_KEEP = 180 * 86400
LEDGER_REVIEWS = 500
LEDGER_BYTES = 8_000_000
# Ledger matching: content read to compare (bytes per blob, blobs per commit), and how alike a
# changed file must stay to the flagged content to still be held.
NORM_LIMIT = 2_000_000
NORM_BLOBS = 500
SIMILAR = 0.5
MOVE_SMALL = 256                          # bytes: below this a moved flagged file must keep a line whole
ACCEPT = "have the owner accept the risk in a terminal with `harness review --accept %s`"
STATE_FILES = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge/stopped-sha",
               "rebase-apply/original-commit")
HEX = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
# The secret and conflict scan in the Claude Code hook: time for all files of one check, and the
# most changed files it reads from the working tree for a command it cannot read in advance.
CONTENT_BUDGET = 20
MAX_WORKTREE_FILES = 3000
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
    env["GIT_OPTIONAL_LOCKS"] = "0"       # a read may refresh the index; it must not write it
    return env


def _git(cwd, *args, index=None, timeout=HOOK_GIT_TIMEOUT, raw=False):
    git = gitsafe.git_binary()
    if not git:
        return None
    if timeout == HOOK_GIT_TIMEOUT:
        timeout = _budget(timeout)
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
    if not options.get("all") and not options.get("paths") and not adds:
        return (current if current is not None else fingerprint(top, timeout=timeout)), None
    out = [None, None]

    def read(index):
        if index is not None:
            out[0] = fingerprint(top, index=index, timeout=timeout)
            out[1] = staged_paths(top, index=index, timeout=timeout)
    _with_commit_index(top, cwd, options, adds, read, timeout)
    return out[0], out[1]


def _with_commit_index(top, cwd, options, adds, use, timeout=HOOK_GIT_TIMEOUT):
    """Build a copy of the index with what the commit stages on the way (adds, -a, paths) and
    call use(path) on it, or use(None) when it cannot be built: a filter in the repository's own
    config, or git failing or too slow. Returns what use returns."""
    take_all, paths = options.get("all"), options.get("paths") or []
    WHY.clear()
    if repo_filters(top, timeout=timeout):
        WHY.append("this repository's git config names a filter program, which the gate does not run")
        return use(None)
    r = _git(top, "rev-parse", "--git-path", "index", timeout=timeout)
    if r is None or r.returncode != 0:
        WHY.append("git did not answer in time" if r is None else "git could not find the index")
        return use(None)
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
                WHY.append("git did not answer in time" if r is None else
                           "`git %s` fails before the command runs; a file it names may not exist yet"
                           % _plain(" ".join(args), 120))
                return use(None)
        return use(index)


WHY = []                                  # why _with_commit_index could not build the index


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


def staged_blobs(top, index=None, timeout=HOOK_GIT_TIMEOUT):
    """{path: (old blob, new blob, new mode)} for the staged changes, both sides of a rename as
    paths of their own, or None when git cannot say. A deleted path has an all-zero new blob."""
    r = _git(top, "diff", "--cached", "--raw", "-z", "--no-renames", "--no-abbrev", "--no-textconv", "--no-ext-diff",
             "--no-color", index=index, timeout=timeout, raw=True)
    if r is None or r.returncode != 0:
        return None
    out, parts, i = {}, r.stdout.split(b"\0"), 0
    while i + 1 < len(parts):
        meta = parts[i].decode("ascii", "replace").lstrip(":").split()
        if len(meta) >= 5:
            out[parts[i + 1].decode("utf-8", "surrogateescape")] = (meta[2], meta[3], meta[1])
        i += 2
    return out


def _zero(sha):
    return not sha or set(sha) == {"0"}


def _cat_blobs(top, shas, limit, timeout=HOOK_GIT_TIMEOUT):
    """{blob: its first `limit` bytes} for the blobs git has; a missing one is left out."""
    git = gitsafe.git_binary()
    shas = [s for s in dict.fromkeys(shas) if HEX.match(s)]
    if not git or not shas:
        return {}
    try:
        proc = subprocess.Popen([git] + gitsafe.HARDEN + ["-C", str(top), "cat-file", "--batch"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=_env(), cwd="/")
    except OSError:
        return {}
    timer = threading.Timer(timeout, proc.kill)
    timer.start()

    def feed():
        # From a thread: written all at once, both pipes fill and the two programs wait on each other.
        try:
            for sha in shas:
                proc.stdin.write(sha.encode("ascii") + b"\n")
        except OSError:
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
    writer = threading.Thread(target=feed, daemon=True)
    writer.start()
    out = {}
    try:
        for _ in shas:
            header = proc.stdout.readline().split()
            if len(header) < 3:
                if not header:
                    break
                continue                  # "<sha> missing"
            size, kept, left = int(header[2]), [], int(header[2])
            while left:
                chunk = proc.stdout.read(min(left, 1 << 20))
                if not chunk:
                    break
                left -= len(chunk)
                if sum(len(c) for c in kept) < limit:
                    kept.append(chunk)
            proc.stdout.read(1)
            if not left:
                out[header[0].decode("ascii", "replace")] = b"".join(kept)[:limit] if size else b""
    except (OSError, ValueError):
        pass
    finally:
        timer.cancel()
        proc.stdout.close()
        proc.wait()
    return out


def worktree_changes(top, untracked=True, timeout=HOOK_GIT_TIMEOUT):
    """Paths whose working-tree content differs from the index, and with untracked the files git
    neither tracks nor ignores, or None when git cannot say. git may hash files to tell, which
    runs a clean filter: callers check repo_filters first."""
    r = _git(top, "diff", "--name-only", "-z", "--no-renames", "--diff-filter=ACMRT", "--no-textconv", "--no-ext-diff",
             timeout=timeout, raw=True)
    if r is None or r.returncode != 0:
        return None
    paths = {p.decode("utf-8", "surrogateescape") for p in r.stdout.split(b"\0") if p}
    if untracked:
        r = _git(top, "ls-files", "-o", "--exclude-standard", "-z", timeout=timeout, raw=True)
        if r is None or r.returncode != 0:
            return None
        paths.update(p.decode("utf-8", "surrogateescape") for p in r.stdout.split(b"\0") if p)
    return sorted(paths)


def _is_commit(top, sha):
    r = _git(top, "cat-file", "-t", sha)
    return r is not None and r.returncode == 0 and r.stdout.strip() == "commit"


def _on_branch(top, sha):
    """True when a branch or a tag holds the commit sha."""
    r = _git(top, "for-each-ref", "--contains", sha, "--count=1", "--format=x", "refs/heads", "refs/tags")
    return r is not None and r.returncode == 0 and bool(r.stdout.strip())


def known_blobs(top, timeout=HOOK_GIT_TIMEOUT):
    """Blobs a merge, cherry-pick, revert or rebase in progress brings from commits that are on a
    branch or a tag already: those of HEAD and of every commit its state files name that a branch
    or tag holds. Empty when none is in progress. A state file that names no such commit (one
    built with commit-tree, or fetched into refs/remotes) is ignored: that content is new."""
    r = _git(top, "rev-parse", "--git-dir", timeout=timeout)
    if r is None or r.returncode != 0 or not r.stdout.strip():
        return set()
    gitdir = Path(r.stdout.strip())
    gitdir = gitdir if gitdir.is_absolute() else Path(top) / gitdir
    refs = []
    for name in STATE_FILES:
        data = safefs.read_small(gitdir / name, 65536) or b""
        for word in data.decode("ascii", "replace").split():
            if HEX.match(word) and _is_commit(top, word) and _on_branch(top, word):
                refs.append(word)
                if name == "REVERT_HEAD":
                    refs.append(word + "^1")
    if not refs:
        return set()
    blobs = set()
    for ref in ["HEAD"] + refs:
        r = _git(top, "ls-tree", "-r", "-z", "--full-tree", ref, timeout=timeout, raw=True)
        if r is not None and r.returncode == 0:
            blobs.update(e.split(b"\t")[0].split(b" ")[2].decode("ascii", "replace")
                         for e in r.stdout.split(b"\0") if b"\t" in e)
    return blobs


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
        ids = [f.get("id") for f in findings if isinstance(f, dict) and isinstance(f.get("id"), str)]
        if len(ids) != len(set(ids)):
            errors.append("security.findings has two findings with the same id")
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


def malformed_blocking(root, fp):
    """The open critical or high findings a stamp that failed validation still lists (two findings
    with one id, a missing field...): a stamp the format rejects never lowers the decision."""
    raw = safefs.read_text(root, stamp_path(root, fp))
    try:
        data = json.loads(raw) if raw is not None else None
    except (ValueError, RecursionError):
        return []
    security = data.get("security") if isinstance(data, dict) else None
    findings = security.get("findings") if isinstance(security, dict) else None
    if not isinstance(findings, list):
        return []
    return [f for f in findings if isinstance(f, dict) and str(f.get("severity", "")).lower() in BLOCKING
            and str(f.get("status", "open")).lower() == "open"]


def _malformed_found(root, since):
    """[(fingerprint, stamp-shaped data)] for the stamps changed since that fail validation yet list
    open critical or high findings. What pre-commit holds on, the ledger keeps, so a commit made
    past that hook (--no-verify) is held at the branch update too: a malformed stamp never lowers
    the decision anywhere."""
    out = []
    for name, st in safefs.list_dir(root, _reviews(root), limit=5000):
        fp = name[:-5]
        if not name.endswith(".json") or not FINGERPRINT.match(fp) or not stat.S_ISREG(st.st_mode) \
                or st.st_mtime < since or load_stamp(root, fp)[0] != "malformed":
            continue
        bad = malformed_blocking(root, fp)
        if bad:
            out.append((fp, _as_stamp(fp, bad)))
    return out


def _as_stamp(fp, findings):
    """Stamp-shaped data for the open critical or high findings of a malformed stamp
    (malformed_blocking), with each missing or odd field given a plain value."""
    out = []
    for n, f in enumerate(findings):
        line = f.get("line")
        out.append({"id": str(f.get("id") or "malformed-%d" % (n + 1)), "severity": str(f.get("severity")).lower(),
                    "title": str(f.get("title") or "(no title)"), "file": f.get("file") if isinstance(f.get("file"), str) else "",
                    "line": line if isinstance(line, int) and not isinstance(line, bool) and line >= 0 else 0,
                    "status": "open"})
    return {"fingerprint": fp, "security": {"status": "malformed", "findings": out}}


def blocking(data, accepted=()):
    """The open critical or high findings of a valid stamp, less those the owner accepted in the
    ledger (accepted: ledger keys)."""
    return [f for f in data["security"]["findings"] if f["severity"] in BLOCKING and f["status"] == "open"
            and _finding_key(data["fingerprint"], f) not in accepted]


def _plain(text, limit=200):
    """Stamp text made safe for a terminal or a hook message: one line, no control or escape characters."""
    text = "".join(c if c.isprintable() else " " for c in str(text))
    return " ".join(text.split())[:limit]


def _finding(f):
    return "[%s] %s %s (%s:%d)" % (f["severity"], _plain(f["id"], 40), _plain(f["title"]), _plain(f["file"]), f["line"])


def _plural(n):
    return "" if n == 1 else "s"


def _accept_hint(ids):
    return ACCEPT % ",".join(sorted({_plain(i, 40) for i in ids}) or ["ID"])


def _verdict_lines(data, accepted=()):
    """[(blocks, message)] for a valid stamp; blocks marks the lines that explain a block."""
    stop = blocking(data, accepted)
    lines = []
    if stop:
        lines.append((True, "%d open critical or high security finding%s for these changes:" % (len(stop), _plural(len(stop)))))
        lines.extend((True, "  " + _finding(f)) for f in stop)
        lines.append((True, "fix them and review again, or " + _accept_hint([f["id"] for f in stop])))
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


def verdict(data, accepted=()):
    """(block, messages) for a valid stamp."""
    lines = _verdict_lines(data, accepted)
    return any(b for b, _ in lines), [m for _, m in lines]


def _created(data):
    try:
        return calendar.timegm(time.strptime(data["created"][:19], "%Y-%m-%dT%H:%M:%S"))
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def _reviews(root):
    return Path(root) / ".harness" / "reviews"


def stamps(root, since=0, with_mtime=False):
    """[(fingerprint, data)] for the valid stamps in .harness/reviews/, newest first: by created,
    then by file time. A stamp dated more than a day ahead is left out, or it would stay the
    newest for good. since: only files changed at or after that time are read. with_mtime adds
    each file's time as a third item."""
    found = []
    limit = time.time() + FUTURE_SLACK
    for name, st in safefs.list_dir(root, _reviews(root), limit=5000):
        fp = name[:-5]
        if not name.endswith(".json") or not FINGERPRINT.match(fp) or not stat.S_ISREG(st.st_mode):
            continue
        if st.st_mtime < since:
            continue
        state, data = load_stamp(root, fp)
        created = _created(data) if state == "ok" else None
        if created is not None and created <= limit:
            found.append((created, st.st_mtime, fp, data))
    found.sort(key=lambda x: (x[0], x[1]), reverse=True)
    if with_mtime:
        return [(fp, data, mtime) for _, mtime, fp, data in found]
    return [(fp, data) for _, _, fp, data in found]


def prune(root):
    """Delete stamps, staged-diff copies and rejected stamps in .harness/reviews/ older than 30
    days, so an old review does not make every later one read as stale. The newest valid stamp
    always stays. Findings already in the review ledger stay there whatever happens to the stamps."""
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


def _reviews_state(top):
    """"ok" (a plain .harness/reviews folder), "none" (no such folder) or "unsafe" (.harness or
    .harness/reviews is a symlink or not a folder: stamps there cannot be read safely)."""
    harness = Path(top) / ".harness"
    if not os.path.lexists(str(harness)):
        return "none"
    if not safefs.is_dir(top, harness):
        return "unsafe"
    reviews = harness / "reviews"
    if not os.path.lexists(str(reviews)):
        return "none"
    return "ok" if safefs.is_dir(top, reviews) else "unsafe"


def _tracked_stamps(top):
    """Names of the files under .harness/reviews that git tracks: stamps that came with the
    repository, which never count as a review of your changes."""
    r = _git(top, "ls-files", "-z", "--", ".harness/reviews", raw=True)
    if r is None or r.returncode != 0:
        return None
    return {os.path.basename(p.decode("utf-8", "surrogateescape")) for p in r.stdout.split(b"\0") if p}


# --- review ledger -----------------------------------------------------------------------

def _key(fp, fid, file="", line=0):
    """A finding's ledger key: its review, id, file and line, so two findings that share an id
    (S1 in two files) never share an entry."""
    return "%s:%s:%s:%d" % (fp[:16], _plain(fid, 40), _plain(file, 200), line if _is_int(line) else 0)


def _finding_key(fp, f):
    return _key(fp, f["id"], f["file"], f["line"])


def _norm_file(top, name):
    """A finding's file as a path relative to the repository root. An absolute path inside the
    repository is made relative; one outside it, or one that climbs out with .., is "", which
    matches every staged file."""
    name = (name or "").strip()
    if name.startswith("/"):
        for base in {str(top).rstrip("/"), os.path.realpath(str(top)).rstrip("/")}:
            if name.startswith(base + "/"):
                name = name[len(base) + 1:]
                break
        else:
            return ""
    name = os.path.normpath(name) if name else ""
    if name in (".", "..") or name.startswith("../"):
        return ""
    return name


def _git_common(top):
    r = _git(top, "rev-parse", "--git-common-dir")
    if r is None or r.returncode != 0 or not r.stdout.strip():
        return None
    path = Path(r.stdout.strip())
    path = path if path.is_absolute() else Path(top) / path
    return Path(os.path.realpath(str(path)))


def ledger_path(top):
    """The review ledger of the repository holding top, in its common git folder, or None."""
    common = _git_common(top)
    return None if common is None else common / LEDGER


def mirror_path(ledger):
    """The copy of a ledger under ~/.ai-rules/data/ledgers, named by its git folder's real path.
    Nothing in a repository can reach it, so a ledger deleted or edited in .git is noticed."""
    # The git folder's inode too: a repository deleted and made again at the same path is a new one.
    try:
        inode = os.stat(str(ledger.parent)).st_ino
    except OSError:
        inode = 0
    key = hashlib.sha256(("%s:%d" % (ledger.parent, inode)).encode("utf-8", "surrogateescape")).hexdigest()[:32]
    return SHARED / "data" / "ledgers" / (key + ".json")


def _existed_path():
    return SHARED / "data" / "ledgers" / "existed.log"


def _ledger_existed(ledger):
    """True when a ledger for this git folder has been written before: an append-only record
    under ~/.ai-rules, so a ledger whose two copies are both deleted is noticed."""
    data = safefs.read_small(_existed_path(), 4 << 20) or b""
    return mirror_path(ledger).stem.encode("ascii") in data.split()


def _record_existed(ledger):
    if _ledger_existed(ledger):
        return
    path = _existed_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, mirror_path(ledger).stem.encode("ascii") + b"\n")
        finally:
            os.close(fd)
    except OSError:
        pass


def _empty_ledger():
    return {"version": 1, "entries": {}, "reviews": {}}


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _ledger_problem(data):
    if not isinstance(data, dict) or data.get("version") != 1:
        return "is not in the ledger format"
    entries, reviews = data.get("entries"), data.get("reviews")
    if not isinstance(entries, dict) or not isinstance(reviews, dict):
        return "is not in the ledger format"
    for e in entries.values():
        if (not isinstance(e, dict) or e.get("status") not in LEDGER_STATUSES
                or not all(isinstance(e.get(k), str) for k in ("stamp", "id", "severity", "title", "file"))
                or not _number(e.get("created")) or not _number(e.get("seen")) or not _is_int(e.get("line"))
                or not isinstance(e.get("blobs"), list) or not all(isinstance(b, str) for b in e["blobs"])
                or not isinstance(e.get("norm", ""), str) or not isinstance(e.get("head", ""), str)):
            return "has an entry that is not in the ledger format"
    for r in reviews.values():
        if (not isinstance(r, dict) or not _number(r.get("created")) or not _number(r.get("recorded"))
                or not isinstance(r.get("paths"), list) or not all(isinstance(p, str) for p in r["paths"])
                or not isinstance(r.get("open_files", []), list)):
            return "has a review that is not in the ledger format"
    return None


def _read_ledger(root, path):
    """(data, problem): data None when there is no file or it cannot be used, problem says why."""
    raw = safefs.read_text(root, path, limit=LEDGER_BYTES)
    if raw is None:
        if safefs.exists(root, path):
            return None, "cannot be read (not a regular UTF-8 file, or too big)"
        return None, None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None, "is not valid JSON"
    problem = _ledger_problem(data)
    if problem:
        return None, problem
    # Keys from before round 2 named only the review and the id.
    for key in [k for k in data["entries"] if k.count(":") == 1]:
        e = data["entries"].pop(key)
        data["entries"].setdefault(_key(e["stamp"], e["id"], e["file"], e["line"]), e)
    return data, None


def _open_keys(data):
    return {k for k, e in (data or _empty_ledger())["entries"].items() if e["status"] == "open"}


def _merge(a, b):
    """The union of two ledgers. An entry open in either stays open: merging never lifts a block."""
    out = _empty_ledger()
    for data in (a, b):
        for k, e in (data or _empty_ledger())["entries"].items():
            have = out["entries"].get(k)
            if have is None or (e["status"] == "open" and have["status"] != "open"):
                out["entries"][k] = dict(e)
        out["reviews"].update((data or _empty_ledger())["reviews"])
        out["scanned"] = max(out.get("scanned", 0), (data or {}).get("scanned", 0))
    return out


TAMPERED = ("the review ledger %s and its copy under ~/.ai-rules disagree on which findings are open, or one of "
            "them is missing or unreadable, so the ledger was changed outside the engine. Commits that the "
            "ledger could hold are blocked until the owner runs `harness review --repair-ledger` in a terminal, "
            "which keeps every finding either copy has open")


def load_ledger(top):
    """(path, ledger, problem). problem says why a ledger file there could not be used. A ledger
    that is missing, unreadable or disagrees with its copy under ~/.ai-rules on what is open
    gives the union of both and ledger["tampered"] = True: the owner repairs it."""
    path = ledger_path(top)
    if path is None:
        return None, _empty_ledger(), None
    data, problem = _read_ledger(path.parent, path)
    mirror = mirror_path(path)
    copy, copy_problem = _read_ledger(SHARED, mirror)
    if copy is None and copy_problem is None:
        if data is None and problem is None and _ledger_existed(path):
            # Both copies are gone, yet a ledger was written here before.
            ledger = _empty_ledger()
            ledger["tampered"] = True
            return path, ledger, "and its copy are both missing, though a ledger was written for this repository before"
        # No copy yet (an install from before the copy existed, or a new ledger): the next save writes it.
        ledger = data or _empty_ledger()
        ledger["unmirrored"] = data is not None
        return path, ledger, problem
    if data is not None and copy is not None and _open_keys(data) == _open_keys(copy):
        return path, _merge(data, copy), None
    if data is None and problem is None and copy is not None and not _open_keys(copy):
        return path, copy, None
    merged = _merge(data, copy)
    merged["tampered"] = True
    return path, merged, problem or copy_problem or "disagrees with its copy"


def save_ledger(path, ledger):
    """Write the ledger and its copy under ~/.ai-rules, without what has been closed for half a year."""
    cutoff = time.time() - LEDGER_KEEP
    entries = {k: e for k, e in ledger["entries"].items()
               if e["status"] == "open" or (e.get("closed") or e["seen"]) >= cutoff}
    reviews = dict(sorted(ledger["reviews"].items(), key=lambda kv: kv[1]["recorded"])[-LEDGER_REVIEWS:])
    data = {"version": 1, "entries": entries, "reviews": reviews, "scanned": ledger.get("scanned", 0)}
    text = json.dumps(data, indent=1, sort_keys=True) + "\n"
    safefs.write_text(path.parent, path, text)
    mirror = mirror_path(path)
    try:
        (SHARED / "data").mkdir(parents=True, exist_ok=True)
        safefs.write_text(SHARED, mirror, text)
    except (safefs.Unsafe, OSError):
        pass
    _record_existed(path)


class _LedgerLock:
    """An exclusive lock for one ledger's read, change and write, so two hooks at once cannot leave
    the ledger and its copy disagreeing. Best effort: without a lock the check still runs."""

    def __init__(self, path):
        self.path = None if path is None else mirror_path(path).with_suffix(".lock")
        self.fd = None

    def __enter__(self):
        if self.path is None:
            return self
        try:
            import fcntl
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            deadline = time.monotonic() + 5
            while True:
                try:
                    fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        break
                    time.sleep(0.05)
        except (OSError, ImportError):
            self.fd = None
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)
        return False


def _norm_hash(data):
    """The content with all white space taken out, hashed: a flagged file reformatted, re-indented
    or given other line ends hashes the same."""
    if not data:
        return ""
    return hashlib.sha256(re.sub(rb"\s+", b"", data[:NORM_LIMIT])).hexdigest()


def _similarity(a, b):
    """How much two contents share, 0 to 1: the share of lines they have in common (each line
    counted as often as it appears in both), as git judges a rename."""
    if a == b:
        return 1.0
    if max(len(a), len(b)) <= 4096:
        import difflib
        return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()
    la = [l.strip() for l in a.splitlines() if l.strip()]
    lb = [l.strip() for l in b.splitlines() if l.strip()]
    if not la or not lb:
        return 0.0
    from collections import Counter
    common = sum((Counter(la) & Counter(lb)).values())
    return 2.0 * common / (len(la) + len(lb))


def _blob_sizes(top, shas):
    """{blob: its size in bytes} for the blobs git has."""
    shas = [x for x in shas if HEX.match(x)]
    if not shas:
        return {}
    git = gitsafe.git_binary()
    if not git:
        return {}
    try:
        r = subprocess.run([git] + gitsafe.HARDEN + ["-C", str(top), "cat-file", "--batch-check=%(objectname) %(objectsize)"],
                           input="".join(x + "\n" for x in shas).encode(), capture_output=True,
                           timeout=_budget(HOOK_GIT_TIMEOUT), env=_env(), cwd="/")
    except (OSError, subprocess.TimeoutExpired):
        return {}
    out = {}
    for line in r.stdout.decode("ascii", "replace").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].isdigit():
            out[parts[0]] = int(parts[1])
    return out


def _head(top):
    r = _git(top, "rev-parse", "-q", "--verify", "HEAD")
    return r.stdout.strip() if r is not None and r.returncode == 0 else ""


def _record(top, ledger, found, fp, staged, tracked):
    """Put the open critical or high findings of the stamps in found into the ledger, record
    which files the stamp for fp (the changes being checked, staged) reviewed, and clear what a
    newer finished security review of those files no longer lists open. Stamps that git tracks
    came with the repository and feed nothing. True when the ledger changed."""
    now = time.time()
    entries, reviews = ledger["entries"], ledger["reviews"]
    changed = bool(ledger.get("unmirrored"))
    recorded, head, contents = [], None, {}
    for sfp, data in found:
        if tracked is not None and sfp + ".json" in tracked:
            continue
        created = _created(data) or int(now)
        current = sfp == fp and staged is not None
        for f in blocking(data):
            key = _finding_key(sfp, f)
            entry = entries.get(key)
            if entry is None:
                if head is None:
                    head = _head(top)
                entry = entries[key] = {"stamp": sfp, "id": _plain(f["id"], 40), "severity": f["severity"],
                                        "title": _plain(f["title"]), "file": _norm_file(top, f["file"]),
                                        "line": f["line"], "created": created, "seen": now, "status": "open",
                                        "blobs": [], "norm": "", "head": head, "closed": None, "by": ""}
                changed = True
            if current and not entry["blobs"]:
                blob = (staged.get(entry["file"]) or (None, None, None))[1]
                if blob and not _zero(blob):
                    if blob not in contents:
                        contents.update(_cat_blobs(top, [blob], NORM_LIMIT))
                    entry["blobs"] = [blob]
                    entry["norm"] = _norm_hash(contents.get(blob, b""))
                    changed = True
        if current and sfp not in reviews and tracked is not None:
            reviews[sfp] = {"created": created, "recorded": now, "paths": sorted(staged),
                            "status": data["security"]["status"],
                            "open_files": sorted({_norm_file(top, f["file"]) for f in blocking(data)})}
            recorded.append(sfp)
            changed = True
    # A finding stays open until a later review that finished its security part covered its file
    # and does not list a blocking finding on that file again, and the flagged content is no
    # longer what is staged. A stamp is a file anyone can write: one that says "nothing open"
    # about the very content a review flagged clears nothing; the owner's --accept does.
    still = None
    for rfp in recorded:
        r = reviews[rfp]
        if r.get("status") != "done":
            continue
        if still is None:
            still = _still_staged(top, entries.values(), staged)
        for entry in entries.values():
            if entry["status"] != "open" or entry["stamp"] == rfp or r["created"] < entry["created"]:
                continue
            if id(entry) in still:
                continue
            name = entry["file"]
            if (name and name in r["paths"] and name not in r["open_files"]) or (not name and not r["open_files"]):
                entry.update(status="cleared", closed=now, by=rfp[:12])
    return changed


def _still_staged(top, entries, staged):
    """ids of the open entries whose flagged blob, or its content with only white space changed,
    is staged (every open entry when git could not list what is staged). Only these are kept from
    a later review's clear; a file merely like the flagged one is not."""
    open_entries = [e for e in entries if e["status"] == "open"]
    if staged is None:
        return {id(e) for e in open_entries}
    blobs = {v[1] for v in staged.values() if not _zero(v[1])}
    norms = None
    out = set()
    for e in open_entries:
        if blobs.intersection(e["blobs"]):
            out.add(id(e))
        elif e.get("norm"):
            if norms is None:
                small = sorted(blobs)[:NORM_BLOBS]
                got = _cat_blobs(top, small, NORM_LIMIT)
                norms = {_norm_hash(got[b]) for b in small if got.get(b)}
            if e["norm"] in norms:
                out.add(id(e))
    return out


def _ledger_hits(top, ledger, staged, skip):
    """(hits, unsure) for a commit of staged ({path: (old blob, new blob, mode)}): hits are the open
    ledger entries that hold it, unsure those whose file it changes into something different
    enough that it needs a new review, but not a block.

    An entry holds a commit that carries the flagged blob under any name, the flagged content
    with only white space changed, or its file still much like the flagged content (a rename
    that follows the file too). A change to the file that leaves little of the flagged content
    (the owner's own rewrite) is unsure. An entry made on another line of history (its HEAD at
    review time is not behind this HEAD: another branch, another worktree) only holds by
    content. With staged None (git could not list it) every entry holds."""
    open_entries = [e for k, e in sorted(ledger["entries"].items(), key=lambda kv: (kv[1]["created"], kv[0]))
                    if e["status"] == "open" and k not in skip]
    if not open_entries:
        return [], []
    if staged is None:
        return open_entries, []
    live = {p: v[1] for p, v in staged.items() if not _zero(v[1])}
    added = {p for p, v in staged.items() if not _zero(v[1]) and _zero(v[0])}
    gone = {p for p, v in staged.items() if _zero(v[1])}
    blobs = set(live.values())
    cache = {}

    def content(shas):
        want = [s for s in shas if s not in cache]
        if want:
            got = _cat_blobs(top, want, NORM_LIMIT)
            for s in want:
                cache[s] = got.get(s)
        return [cache[s] for s in shas]

    norms = None
    sizes = None
    lineage = {}
    current = None
    hits, unsure = [], []
    for e in open_entries:
        if blobs.intersection(e["blobs"]):
            hits.append(e)
            continue
        if e.get("norm"):
            if norms is None:
                small = [b for b in blobs][:NORM_BLOBS]
                norms = {_norm_hash(c) for c in content(small) if c}
            if e["norm"] in norms:
                hits.append(e)
                continue
        name = e["file"]
        if not name:
            if not e["blobs"]:
                hits.append(e)        # neither file nor content known: every commit with changes
            continue
        candidates = [name] if name in live else []
        moved = name not in live
        if moved:
            # The flagged file is not in this commit under its name (moved, copied, or never in
            # HEAD and renamed before its first commit): any new file of a like size may be it.
            candidates += sorted(added)
        if not candidates:
            continue
        if e.get("head"):
            if current is None:
                current = _head(top)
            if e["head"] not in lineage:
                r = _git(top, "merge-base", "--is-ancestor", e["head"], current) if current else None
                lineage[e["head"]] = r is None or r.returncode != 1
            if not lineage[e["head"]]:
                continue
        if not e["blobs"]:
            if name in live:
                hits.append(e)
            continue
        flagged = content(e["blobs"][:1])[0]
        if flagged is None:
            hits.append(e) if name in live else None
            continue
        if moved:
            if sizes is None:
                sizes = _blob_sizes(top, sorted(set(live[p] for p in added)))
            low, high = len(flagged) // 2, max(len(flagged) * 2, len(flagged) + 256)
            candidates = [p for p in candidates if low <= sizes.get(live[p], -1) <= high][:NORM_BLOBS]
            if not candidates:
                continue
        found = content([live[p] for p in candidates])
        if moved and len(flagged) < MOVE_SMALL:
            # A short flagged file looks like many short files: a new file must also hold one of
            # its lines whole.
            lines = {l.strip() for l in flagged.splitlines() if len(l.strip()) >= 8}
            found = [c for c in found if c and lines & {l.strip() for l in c.splitlines()}]
            if not found:
                continue
        best = max(_similarity(flagged, c or b"") for c in found)
        if best >= SIMILAR:
            hits.append(e)
        elif name in live:
            unsure.append(e)
    return hits, unsure


def repair_ledger(top):
    """Write the union of the ledger and its copy to both: the owner's repair, which keeps every
    finding open that either copy has open. Returns the number of open findings."""
    path = ledger_path(top)
    if path is None:
        return None
    with _LedgerLock(path):
        data, _ = _read_ledger(path.parent, path)
        copy, _ = _read_ledger(SHARED, mirror_path(path))
        merged = _merge(data, copy)
        save_ledger(path, merged)
    return len(_open_keys(merged))


def ledger_repair_needed(top):
    """The message for a ledger that was changed outside the engine, else None."""
    path, ledger, _ = load_ledger(top)
    return TAMPERED % path if ledger.get("tampered") else None


def review_check(top, fp, staged, quiet=False):
    """(state, info, [(blocks, message)]) from the review stamps and the ledger for a commit of
    staged (staged_blobs) in top. fp is its fingerprint, None when it could not be read. state
    and info are load_stamp's for fp ("unread" without fp, "unsafe" when the review folder
    cannot be read safely, "tracked" when git tracks the stamp, so it came with the repository).
    quiet: blocking lines only."""
    with _LedgerLock(ledger_path(top)):
        return _review_check(top, fp, staged, quiet)


def _review_check(top, fp, staged, quiet):
    path, ledger, problem = load_ledger(top)
    lines = []
    tampered = bool(ledger.get("tampered"))
    if tampered:
        lines.append((True, TAMPERED % path))
    elif problem and not quiet:
        lines.append((False, "the review ledger %s %s; open findings are read again from the stamps" % (path, problem)))
    folder = _reviews_state(top)
    # Only stamps written since the last check are read again; the exact stamp always is.
    since = 0 if (problem or tampered) else ledger.get("scanned", 0) - 2
    listed = stamps(top, since=since, with_mtime=True) if folder == "ok" else []
    found = [(f, d) for f, d, _ in listed] + (_malformed_found(top, since) if folder == "ok" else [])
    newest = max([m for _, _, m in listed] or [0])
    if fp is None:
        state, info = "unread", None
    elif folder == "unsafe":
        state, info = "unsafe", None
    else:
        state, info = load_stamp(top, fp)
    tracked = _tracked_stamps(top) if (found or state in ("ok", "malformed")) else set()
    if state == "ok" and tracked is not None and fp + ".json" in tracked:
        state, info = "tracked", None
    if state == "ok" and not any(f == fp for f, _ in found):
        found.insert(0, (fp, info))
    bad = malformed_blocking(top, fp) if state == "malformed" else []
    if bad and not any(f == fp for f, _ in found):
        found.append((fp, _as_stamp(fp, bad)))
    changed = _record(top, ledger, found, fp, staged, tracked)
    if newest > ledger.get("scanned", 0):
        ledger["scanned"] = newest
        changed = True
    accepted = {k for k, e in ledger["entries"].items() if e["status"] == "accepted"}
    shown = set()
    if state == "ok":
        lines.extend(_verdict_lines(info, accepted))
        shown = {_finding_key(fp, f) for f in blocking(info, accepted)}
    elif state == "malformed":
        shown = {_finding_key(fp, f) for f in blocking(_as_stamp(fp, bad))}
        if bad:
            names = "; ".join(_plain("%s %s %s" % (f.get("severity"), f.get("id", ""), f.get("title") or "(no title)"), 120) for f in bad[:5])
            lines.append((True, "the review stamp %s does not match the format (%s), and it lists %d open critical or "
                                "high finding%s: %s; fix them and review again with /precommit (a stamp the format "
                                "rejects cannot be accepted)" % (stamp_path(top, fp).relative_to(top),
                                                                 _plain("; ".join(info or []), 200), len(bad),
                                                                 _plural(len(bad)), names)))
    hits, unsure = _ledger_hits(top, ledger, staged, shown)
    if hits:
        lines.append((True, "%d open critical or high security finding%s from an earlier review, on files or content "
                            "staged now (the review ledger in the git folder):" % (len(hits), _plural(len(hits)))))
        lines.extend((True, "  %s (review %s)" % (_finding(e), e["stamp"][:12])) for e in hits)
        lines.append((True, "the staged changes are not the ones reviewed: " + AGAIN + " (or `harness review` in a "
                            "terminal), or " + _accept_hint([e["id"] for e in hits])))
    if unsure and not quiet:
        lines.append((False, "needs review: %s changed a lot since a review flagged %s there, so it is not held; "
                             "review the new version with /precommit" % (
                                 ", ".join(sorted({_plain(e["file"]) for e in unsure})),
                                 ", ".join(sorted({_plain(e["id"], 40) for e in unsure})))))
    if folder == "unsafe":
        # A stamp written through the link (os.path follows it) means a review was attempted.
        attempted = fp is not None and os.path.exists(str(stamp_path(top, fp)))
        text = (".harness or .harness/reviews in %s is a symlink or not a plain folder, so review stamps there "
                "cannot be read safely; remove the link, make .harness a plain folder and review again" % top)
        if attempted:
            lines.append((True, text))
        elif not quiet:
            lines.append((False, text))
    if changed and path is not None and not tampered:
        try:
            save_ledger(path, ledger)
        except (safefs.Unsafe, OSError) as exc:
            if not quiet:
                lines.append((False, "the review ledger %s could not be written (%s)" % (path, _plain(exc))))
    return state, info, lines


class OwnerOnly(Exception):
    """An owner's decision attempted from somewhere that is not the owner's own terminal."""


def _owner_tty():
    """Open the process's controlling terminal. Some sandboxes deny the /dev/tty alias while
    allowing the same terminal device by its ttyname, so try that name only after verifying stdin
    is a terminal in this process's foreground process group."""
    try:
        return os.open("/dev/tty", os.O_RDWR)
    except OSError:
        try:
            if not os.isatty(0) or os.tcgetpgrp(0) != os.getpgrp():
                return None
            return os.open(os.ttyname(0), os.O_RDWR | os.O_NOCTTY)
        except OSError:
            return None


def owner_terminal():
    """(True, "") when this process runs in the foreground of a real terminal and not inside a
    Claude Code session, else (False, why). Accepting a finding or repairing the ledger needs it.
    A guardrail: a program that fakes a terminal (script, expect) and clears the session
    variables gets past it, and the Claude Code hook holds those commands."""
    for var in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT"):
        if os.environ.get(var):
            return False, "it runs inside a Claude Code session (%s is set)" % var
    fd = _owner_tty()
    if fd is None:
        return False, "it has no terminal"
    try:
        if os.tcgetpgrp(fd) != os.getpgrp():
            return False, "it does not run in the foreground of its terminal"
    except OSError:
        return False, "it has no terminal"
    finally:
        os.close(fd)
    return True, ""


def gate_bypass_allowed():
    """True only for an explicit bypass from the owner's terminal outside Claude Code."""
    if os.environ.get("AI_GATE_BYPASS") != "1" or any(k.startswith("CLAUDE") for k in os.environ):
        return False
    return owner_terminal()[0]


def accept(top, ids=(), everything=False, dry_run=False):
    """Mark the open ledger findings with these ids (a finding id such as S1, or a ledger key)
    accepted, or every open one. Records what the stamps hold first. Returns [(key, entry)].
    Raises OwnerOnly unless it runs in the owner's own terminal (owner_terminal); a dry run
    only lists."""
    if not dry_run:
        ok, why = owner_terminal()
        if not ok:
            raise OwnerOnly(why)
    fp = fingerprint(top, timeout=CLI_GIT_TIMEOUT)
    review_check(top, fp, staged_blobs(top, timeout=CLI_GIT_TIMEOUT))
    path = ledger_path(top)
    if path is None:
        return []
    with _LedgerLock(path):
        path, ledger, _ = load_ledger(top)
        wanted = {i.strip().lower() for i in ids if i.strip()}
        done = [(k, e) for k, e in sorted(ledger["entries"].items())
                if e["status"] == "open" and (everything or e["id"].lower() in wanted or k.lower() in wanted)]
        if done and not dry_run and not ledger.get("tampered"):
            now = time.time()
            for _, e in done:
                e.update(status="accepted", closed=now, by="owner")
            save_ledger(path, ledger)
    return done


def transaction_lines(top, blobs):
    """[(blocks, message)] for new commits the reference-transaction or pre-push hook checks:
    review stamps written since the last check go into the ledger first, then the open ledger
    findings on the blobs the commits bring (blobs: [(blob, path)]) block, and so does a ledger
    that was deleted or changed by hand. A repository git cannot place (a clone half made) has
    no ledger yet."""
    path = ledger_path(top)
    if path is None:
        return []
    if not path.exists() and not mirror_path(path).exists() and not _ledger_existed(path) and \
            not (Path(top) / ".harness" / "reviews").is_dir():
        return []
    staged = {p: ("0" * 40, sha, "100644") for sha, p in blobs}
    _, _, lines = review_check(top, None, staged, quiet=True)
    return [(b, m.replace("on files or content staged now", "on files or content in these commits")
             .replace("the staged changes are not the ones reviewed: ", "")) for b, m in lines if b]


# --- the git hook ---------------------------------------------------------------------------

# --- what the owner decided, as the gate reads it --------------------------------------------
#
# harness-exclude, trusted and a repository's .harness/config.json turn the gate down. A Claude
# Code session can write them (a Write tool call, a program), so the gate reads them as they were
# when the session started: SessionStart records the lines of harness-exclude and trusted in
# ~/.ai-rules/data/sessions/<id>.json (Stop keeps the record fresh, SessionEnd removes it). While
# any session is live, a line added since the oldest live session started does not count for the
# gate unless the owner confirmed it with a terminal command (harness trust); a config.json
# changed since then is not read. Its time of change (ctime) cannot be set back by a program.
# For the gate that is not enough on its own, since a session ends: a harness-exclude line and a
# config.json count only once the owner confirmed them in a terminal (harness confirm, recorded in
# ~/.ai-rules/data/confirmed.json), or when they were there before the first run of this version
# (gate_confirmations, gate_exclude_lines, gate_config_ok).

SESSION_LIVE = 24 * 3600


def _sessions_dir():
    return SHARED / "data" / "sessions"


def _owner_lines(name):
    try:
        return (SHARED / name).read_text(encoding="utf-8").split("\n")
    except (OSError, UnicodeDecodeError):
        return []


def session_start(session_id, cwd=None):
    """Record what harness-exclude and trusted hold as a Claude Code session starts."""
    if not isinstance(session_id, str) or not re.match(r"^[A-Za-z0-9_-]{1,128}$", session_id):
        return
    folder = _sessions_dir()
    folder.mkdir(parents=True, exist_ok=True)
    data = {"start": time.time(), "harness-exclude": _owner_lines("harness-exclude"),
            "trusted": _owner_lines("trusted")}
    path = folder / (session_id + ".json")
    if path.exists():
        return
    safefs.write_text(SHARED, path, json.dumps(data))


def session_touch(session_id):
    if isinstance(session_id, str) and re.match(r"^[A-Za-z0-9_-]{1,128}$", session_id):
        try:
            os.utime(str(_sessions_dir() / (session_id + ".json")))
        except OSError:
            pass


def session_end(session_id):
    if isinstance(session_id, str) and re.match(r"^[A-Za-z0-9_-]{1,128}$", session_id):
        try:
            os.remove(str(_sessions_dir() / (session_id + ".json")))
        except OSError:
            pass


def _live_sessions():
    """[(start, record)] of the Claude Code sessions that are live (seen in the last day)."""
    out = []
    cutoff = time.time() - SESSION_LIVE
    try:
        names = os.listdir(str(_sessions_dir()))
    except OSError:
        return out
    for name in names:
        path = _sessions_dir() / name
        try:
            if not name.endswith(".json") or path.is_symlink() or path.stat().st_mtime < cutoff:
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        if isinstance(data, dict) and _number(data.get("start")):
            out.append((data["start"], data))
    return out


def changed_in_session(path):
    """True when the file at path changed since the oldest live Claude Code session started."""
    live = _live_sessions()
    if not live:
        return False
    try:
        return os.stat(str(path)).st_ctime >= min(start for start, _ in live) - 1
    except OSError:
        return False


def owner_confirm(name, line):
    """Record that the owner, in a terminal, added this line to harness-exclude or trusted."""
    path = SHARED / "data" / "owner-confirmed.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        data = {}
    data = data if isinstance(data, dict) else {}
    data.setdefault(name, [])
    if line not in data[name]:
        data[name].append(line)
    path.parent.mkdir(parents=True, exist_ok=True)
    safefs.write_text(SHARED, path, json.dumps(data))


def confirmed_lines(name):
    """The lines of ~/.ai-rules/<name> (harness-exclude or trusted) the gate honours: all of them,
    unless the file changed during a live Claude Code session; then only those every live session
    saw at its start, and those the owner confirmed in a terminal."""
    lines = _owner_lines(name)
    if not changed_in_session(SHARED / name):
        return lines
    seen = None
    for _, data in _live_sessions():
        have = set(data.get(name) or []) if isinstance(data.get(name), list) else set()
        seen = have if seen is None else seen & have
    try:
        confirmed = json.loads((SHARED / "data" / "owner-confirmed.json").read_text(encoding="utf-8")).get(name) or []
    except (OSError, ValueError, UnicodeDecodeError, AttributeError):
        confirmed = []
    allowed = (seen or set()) | {c for c in confirmed if isinstance(c, str)}
    return [l for l in lines if l in allowed or not l.strip() or l.lstrip().startswith("#")]


def unconfirmed(name):
    """The lines of ~/.ai-rules/<name> the gate does not honour yet: for harness-exclude those the
    owner has not confirmed (gate_confirmations), for trusted confirmed_lines."""
    lines = [l for l in _owner_lines(name) if l.strip() and not l.lstrip().startswith("#")]
    if name == "harness-exclude":
        confirmed = gate_confirmations()[0]
        return [l for l in lines if _digest(l.strip()) not in confirmed]
    kept = set(confirmed_lines(name))
    return [l for l in lines if l not in kept]


CONFIRMED = "confirmed.json"


def _digest(text):
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()


def gate_confirmations():
    """~/.ai-rules/data/confirmed.json: what the owner confirmed in a terminal (harness confirm),
    {"exclude": [sha256 of a harness-exclude line, stripped], "config": {"<repo top>": "<sha256 of
    its .harness/config.json>"}, "since": time}. A change that reaches the gate's switches by any
    other route, in a Claude Code session or after it, stays pending until the owner confirms it.
    The first run after an upgrade takes what is there then (the lines no live session added) as
    confirmed, once."""
    path = SHARED / "data" / CONFIRMED
    raw = safefs.read_small(path, 1 << 20)
    try:
        data = json.loads(raw.decode("utf-8")) if raw is not None else None
    except (ValueError, UnicodeDecodeError):
        data = {}
    if data is None:
        data = {"exclude": sorted({_digest(l.strip()) for l in confirmed_lines("harness-exclude")
                                   if l.strip() and not l.lstrip().startswith("#")}),
                "config": {}, "since": time.time()}
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            safefs.write_text(SHARED, path, json.dumps(data))
        except (safefs.Unsafe, OSError):
            pass
    if not isinstance(data, dict):
        data = {}
    exclude = data.get("exclude") if isinstance(data.get("exclude"), list) else []
    config = data.get("config") if isinstance(data.get("config"), dict) else {}
    since = data.get("since") if _number(data.get("since")) else 0
    return set(e for e in exclude if isinstance(e, str)), config, since


def _installed_source():
    """The ai-dotfiles checkout this install came from (~/.ai-rules/source), or None."""
    raw = safefs.read_small(SHARED / "source", 4096)
    text = raw.decode("utf-8", "replace").strip() if raw else ""
    return str(project.canonical(text)) if text.startswith("/") else None


def gate_exclude_lines():
    """The lines of harness-exclude the gate honours: those the owner confirmed. The installer's
    own line for its source checkout keeps only the engine out (engine-skip), never the gate."""
    confirmed, _, _ = gate_confirmations()
    source = _installed_source()
    out = []
    for line in _owner_lines("harness-exclude"):
        bare = line.strip()
        if not bare or bare.startswith("#"):
            continue
        if _digest(bare) not in confirmed:
            continue
        if source is not None and not any(c in bare for c in "*?[") \
                and str(project.canonical(os.path.expanduser(bare))) == source:
            continue
        out.append(line)
    return out


def _gate_excludes():
    out = []
    for line in gate_exclude_lines():
        line = line.strip()
        if line and not line.startswith("#"):
            out.append(str(project.canonical(os.path.expanduser(line))) if not any(c in line for c in "*?[")
                       else project._canonical_glob(line))
    return out


def gate_trusted(root):
    """generate.is_trusted as the gate reads it: a trust line added during a live Claude Code
    session counts only once the owner confirms it with `harness trust` in a terminal."""
    from . import generate
    if not changed_in_session(SHARED / "trusted"):
        return generate.is_trusted(Path(root))
    with tempfile.TemporaryDirectory(prefix="gate-trust-") as tmp:
        path = Path(tmp) / "trusted"
        path.write_text("\n".join(confirmed_lines("trusted")) + "\n", encoding="utf-8")
        return project.is_trusted(Path(root), project.load_trusted(path))


def gate_config_ok(top):
    """True when the gate may read .harness/config.json in top: the owner confirmed this content
    (harness confirm), or it is unchanged since before the first run of this version and did not
    change during a live Claude Code session."""
    path = Path(top) / ".harness" / "config.json"
    raw = safefs.read_small(path, 1 << 20)
    if raw is None:
        return True
    _, config, since = gate_confirmations()
    key = str(project.canonical(str(top)))
    if key in config:
        return config[key] == hashlib.sha256(raw).hexdigest()
    try:
        older = os.lstat(str(path)).st_ctime < since
    except OSError:
        return False
    return older and not changed_in_session(path)


def skip_file_counts(root):
    """True when a .harness-skip at root keeps the engine out: it is yours, so untracked, or in a
    repository you trust. One that came with someone else's repository does not switch it off."""
    if not os.path.lexists(os.path.join(str(root), ".harness-skip")):
        return False
    from . import generate
    return gate_trusted(Path(root)) or not generate._tracked_any(Path(root), ".harness-skip")


def gate_exclusion(top):
    """"listed" (the repo or the project it belongs to is in ~/.ai-rules/harness-exclude, on a line
    the owner confirmed: gate_exclude_lines), "skip" (a .harness-skip that counts) or "none".
    Nothing the repository holds, such as the URL of a remote, makes it listed."""
    patterns = _gate_excludes()
    root, _ = project.locate(top)
    folders = [Path(top)] + ([root] if root is not None and root != Path(top) else [])
    if any(project.is_excluded(f, patterns, skip_file=False) for f in folders):
        return "listed"
    return "skip" if any(skip_file_counts(f) for f in folders) else "none"


def gate_mode(top):
    """"off": listed in harness-exclude, so nothing is checked. "quiet": the engine is switched off
    or a .harness-skip of yours is there; secrets, conflict markers and findings already in the
    review ledger still block, and nothing else is said. "on": everything."""
    found = gate_exclusion(top)
    if found == "listed":
        return "off"
    return "quiet" if found == "skip" or harness_off() else "on"


def excluded(top):
    """True when the engine is off, or the repo (or the project it belongs to) is kept out by
    ~/.ai-rules/harness-exclude or by a .harness-skip that counts (skip_file_counts)."""
    return gate_mode(top) != "on"


def _state_note(top, fp, state, info):
    if state == "unread":
        return "the staged changes could not be read, so the review stamp was not checked"
    if state == "stale":
        return "the last review was for other changes, so " + NOT_RUN + "; " + FIX
    if state == "malformed":
        return "the review stamp %s is malformed and was ignored: %s" % (
            stamp_path(top, fp).relative_to(top), _plain("; ".join(info), 400))
    if state == "unsafe":
        return None
    if state == "tracked":
        return ("the review stamp for these changes is tracked by git, so it came with the repository and does "
                "not count; " + NOT_RUN + "; " + FIX)
    return NOT_RUN + "; " + FIX


def stamp_lines(root):
    """(block, [(blocks, message)]) for the staged changes of the repo holding root, for the git
    pre-commit hook: block on an open critical or high finding in the stamp for exactly these
    changes, or in the review ledger on a file or content staged now. Every other outcome, an
    error included, is at most a warning."""
    try:
        top = toplevel(root)
        if top is None:
            return False, []
        mode = gate_mode(top)
        if mode == "off":
            return False, []
        fp = fingerprint(top)
        if fp == EMPTY:
            return False, []
        if mode == "on":
            prune(top)
        state, info, lines = review_check(top, fp, staged_blobs(top), quiet=mode == "quiet")
        held = [line for line in lines if line[0]]
        if held or mode == "quiet":
            return bool(held), (lines if mode == "on" else held)
        if state == "ok":
            return False, lines
        note = _state_note(top, fp, state, info)
        return False, ([(False, note)] if note else []) + lines
    except Exception as exc:          # a broken check must never stop a commit by itself
        return False, [(False, "the review stamp was not checked (%s)" % _plain(exc))]


def stamp_verdict(root):
    """(block, messages): stamp_lines without the per-line marks."""
    block, lines = stamp_lines(root)
    return block, [m for _, m in lines]


# --- secrets and conflict markers --------------------------------------------------------

_GATE = []


def _commit_gate():
    """bin/commit-gate of the install this engine belongs to, loaded as a module, or None."""
    if not _GATE:
        module = None
        path = Path(__file__).resolve().parent.parent / "bin" / "commit-gate"
        try:
            loader = importlib.machinery.SourceFileLoader("ai_dotfiles_commit_gate", str(path))
            module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
            loader.exec_module(module)
        except Exception:
            module = None
        _GATE.append(module)
    return _GATE[0]


def _levels(top, gate):
    try:
        return gate.load_config(str(top))
    except Exception:
        return {"conflict": "block", "security_review": "block"}


def _scan_into(gate, levels, name, data, deadline, out, sizes=None):
    marker = 7
    if sizes is not None and b"<<<" in data and b"===" in data and b">>>" in data:
        # Markers shorter than seven come only from a conflict-marker-size attribute: read it
        # only for a file that could hold them.
        if "map" not in sizes:
            sizes["map"] = gate.marker_sizes(sizes["top"], sizes["paths"], sizes["extra"])
        marker = sizes["map"].get(name, sizes["map"].get(None, 7))
    for level, line, col, rule, message in gate.scan_bytes(name, data, deadline=deadline, marker=marker):
        blocks = level == "HARD" and (rule != "conflict" or levels.get("conflict", "block") == "block")
        out.append((blocks, "%s  %s:%d:%d  %s" % (rule, _plain(name), line, col, message)))


def content_check(top, index=None, staged=None, worktree=None, budget=CONTENT_BUDGET, named=()):
    """(lines, gaps): lines are [(blocks, message)] for secrets and conflict markers in what a
    commit from this index records: the staged blobs that differ from HEAD (a mode change alone
    is not new content) and from what a merge, cherry-pick or rebase in progress brings. With
    worktree "tracked" also changed tracked files on disk, with "all" also the untracked files
    the command names (named: its words). In a repository whose own config names a filter
    program, git is never asked what changed (that can run the filter): the tracked files are
    read from disk as they are. gaps says what could not be checked. Secret values are never
    part of a message."""
    gate = _commit_gate()
    if gate is None:
        return [], ["the secret and conflict scan (bin/commit-gate) is not installed"]
    levels = _levels(top, gate)
    deadline = time.monotonic() + _budget(budget)
    out, gaps = [], []
    if staged is None:
        staged = staged_blobs(top, index)
    if staged is None:
        return [], ["git could not list the staged changes"]
    known = known_blobs(top)
    items = [(p, new) for p, (old, new, mode) in sorted(staged.items())
             if mode not in ("120000", "160000") and not _zero(new) and new != old and new not in known]
    data = _cat_blobs(top, [sha for _, sha in items], gate.MAX_BYTES + 1)
    sizes = None
    if hasattr(gate, "marker_sizes"):
        sizes = {"top": top, "paths": sorted(staged), "extra": [
            data[sha].decode("utf-8", "replace") for name, sha in items
            if os.path.basename(name) == ".gitattributes" and sha in data]}
    for name, sha in items:
        if sha not in data:
            gaps.append("%s could not be read from git" % _plain(name))
            continue
        _scan_into(gate, levels, name, data[sha], deadline, out, sizes)
    if worktree:
        if repo_filters(top):
            # ls-files reads only the index: no file is hashed, so no filter runs.
            r = _git(top, "ls-files", "-z", *(["-c", "-o", "--exclude-standard"] if worktree == "all" else []),
                     timeout=_budget(HOOK_GIT_TIMEOUT), raw=True)
            changed = None if r is None or r.returncode != 0 else sorted(
                p.decode("utf-8", "surrogateescape") for p in r.stdout.split(b"\0") if p)
        else:
            changed = worktree_changes(top, untracked=worktree == "all", timeout=_budget(HOOK_GIT_TIMEOUT))
        if changed is not None and worktree in ("named", "all"):
            changed = sorted(set(changed) | set(_named_files(top, named)))
        if changed is None:
            gaps.append("git could not list the changed files in the working tree")
        elif len(changed) > MAX_WORKTREE_FILES:
            gaps.append("more than %d changed or untracked files in the working tree" % MAX_WORKTREE_FILES)
        else:
            if sizes is not None:
                sizes = {"top": top, "paths": sorted(set(sizes["paths"]) | set(changed)), "extra": sizes["extra"]}
            for name in changed:
                if time.monotonic() > deadline:
                    gaps.append("the scan ran out of time")
                    break
                blob = safefs.read_bytes(top, Path(top) / name, gate.MAX_BYTES + 1)
                if blob is not None:          # a symlink, a folder or something else that is not a file
                    _scan_into(gate, levels, name, blob, deadline, out, sizes)
    return out, gaps


def _named_files(top, words):
    """The words of a command that name a file inside top, as paths relative to top. The ignored
    ones too: a command that names a file means to use it."""
    out = []
    base = os.path.realpath(str(top))
    for word in words or ():
        if len(word) > 4096 or any(c in word for c in "*?[$`"):
            continue
        for folder in (str(top),):
            path = os.path.realpath(os.path.join(folder, os.path.expanduser(word)))
            if path.startswith(base + "/") and os.path.isfile(path):
                out.append(os.path.relpath(path, base))
    return out[:MAX_WORKTREE_FILES]


_DEADLINE = []


def _budget(default):
    """Seconds a step may take: its own limit, cut to what is left of the hook's one deadline."""
    if not _DEADLINE:
        return default
    return max(0.2, min(default, _DEADLINE[0] - time.monotonic()))


class OutOfTime(Exception):
    """The Claude Code hook's deadline passed."""


def text_check(text):
    """[message] for secrets in the text of a command (a value it writes to a file and commits)."""
    gate = _commit_gate()
    if gate is None or not text:
        return []
    return ["%s  (the command text)  %s" % (rule, message)
            for level, line, col, rule, message in gate.scan_bytes("command", text.encode("utf-8", "replace"),
                                                                   secrets_only=True) if level == "HARD"]


def patch_check(files, folder):
    """[(blocks, message)] for secrets on the added lines of patch files a command applies."""
    gate = _commit_gate()
    out = []
    if gate is None:
        return out
    for name in files:
        path = os.path.join(folder, os.path.expanduser(name))
        try:
            with open(path, "rb") as fh:
                data = fh.read(gate.MAX_BYTES)
        except OSError:
            continue
        added = b"\n".join(line[1:] for line in data.split(b"\n") if line.startswith(b"+") and not line.startswith(b"+++"))
        for level, line, col, rule, message in gate.scan_bytes(name, added, secrets_only=True):
            if level == "HARD":
                out.append((True, "%s  %s (an added line)  %s" % (rule, _plain(name), message)))
    return out


def gate_check(top, index, fp, mode, worktree=None, named=()):
    """Everything that blocks a commit from this index of top: review findings (the stamp for fp
    and the ledger), secrets and conflict markers. {"held", "notes", "gaps", "state", "info"};
    held and notes are messages, gaps what could not be checked."""
    if _DEADLINE and time.monotonic() > _DEADLINE[0]:
        raise OutOfTime()
    staged = staged_blobs(top, index)
    state, info, lines = review_check(top, fp, staged, quiet=mode == "quiet")
    content, gaps = content_check(top, index, staged, worktree, named=named)
    gate = _commit_gate()
    levels = _levels(top, gate) if gate is not None else {}
    review_warn = levels.get("security_review") == "warn"
    held = [m for b, m in lines if b and not review_warn] + [m for b, m in content if b]
    notes = [] if mode == "quiet" else [m for b, m in lines if not b or review_warn] + [m for b, m in content if not b]
    return {"held": held, "notes": notes, "gaps": gaps, "state": state, "info": info}


# --- the Claude Code hook: reading a shell command -------------------------------------------

GIT_VALUE_OPTIONS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix",
                     "--attr-source"}
COMMIT_VALUE_SHORT = set("mFCct")
COMMIT_VALUE_LONG = {"--message", "--file", "--reuse-message", "--reedit-message", "--template", "--author",
                     "--date", "--cleanup", "--fixup", "--squash", "--trailer", "--pathspec-from-file"}
SEPARATORS = {";", "&&", "||", "|", "&", "|&", "\n", "(", ")", ";;", "&;"}
REDIRECTS = {"<", ">", ">>", ">&", "<&", "&>", "&>>", ">|", "<<", "<<<", "<>", "<<-"}
KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "}", "time", "done", "fi"}
# Programs that run the command after them. The words up to the next command the hook knows
# (git, a shell, eval, an interpreter...) are their own options.
WRAPPERS = {"command", "exec", "nohup", "builtin", "nice", "sudo", "doas", "timeout", "gtimeout", "stdbuf", "ionice",
            "chronic", "caffeinate", "unbuffer", "setsid", "flock", "nocorrect", "noglob", "function", "coproc", "arch",
            "time", "xcrun", "rlwrap", "torsocks", "proxychains", "proxychains4", "chrt", "taskset", "nsenter",
            "firejail", "sandbox-exec", "with-contenv", "dotenv", "direnv", "taskpolicy", "renice",
            "lldb", "gdb", "valgrind", "strace", "ltrace", "dtruss", "perf"}
# Programs that run a command whose arguments they make up: what they run cannot be read here.
RUNNERS = {"xargs", "parallel", "find", "watch", "entr", "fd", "script", "flatpak-spawn"}
# Shells, and editors that run shell commands from their arguments or input (ed '!cmd', vi
# +'!cmd').
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "mksh", "oksh", "pdksh", "ash", "csh", "tcsh", "fish", "yash", "posh",
          "xonsh", "elvish", "nu", "rc", "es", "busybox"}
EDITORS = {"ed", "ex", "vi", "vim", "nvim", "view", "rvim", "rview", "vimdiff", "gvim", "evim"}
_SHELL_WORDS = "|".join(sorted(SHELLS | EDITORS, key=len, reverse=True))
_INTERPRETER_WORDS = (r"python[0-9.]*|pypy[0-9.]*|node|nodejs|deno|bun|perl[0-9.]*|ruby[0-9.]*|php[0-9.]*|osascript|"
                      r"tclsh|lua[0-9.]*|Rscript|awk|gawk|expect|wish|swift|groovy|jshell|pwsh")
INTERPRETER = re.compile(r"^(?:" + _INTERPRETER_WORDS + r")$")
# Programs that run steps from a file in the folder (a Makefile, package.json scripts...): what they
# run is read from that file, and one that names git is unreadable here.
TASK_RUNNERS = {"make": ("Makefile", "makefile", "GNUmakefile"), "gmake": ("Makefile", "makefile", "GNUmakefile"),
                "npm": ("package.json",), "pnpm": ("package.json",), "yarn": ("package.json",), "npx": ("package.json",),
                "bun": ("package.json",), "just": ("justfile", "Justfile", ".justfile"), "rake": ("Rakefile",),
                "task": ("Taskfile.yml", "Taskfile.yaml"), "tox": ("tox.ini",), "nox": ("noxfile.py",),
                "invoke": ("tasks.py",), "poe": ("pyproject.toml",), "cargo": ("Cargo.toml",), "mise": (".mise.toml",)}
# npm (yarn, pnpm, bun) subcommands that run no package.json script.
NPM_NO_SCRIPTS = {"ls", "list", "ll", "la", "outdated", "audit", "view", "v", "info", "show", "pkg", "exec", "x", "help",
                  "config", "get", "search", "whoami", "ping", "doctor", "explain", "why", "fund", "root", "prefix",
                  "bin", "docs", "home", "repo", "bugs", "cache", "query", "sbom", "dist-tag", "owner", "login",
                  "logout", "token", "licenses", "dlx"}
# Programs that write files: run before a commit that skips the git hook, what they write cannot
# be seen in advance.
FILE_WRITERS = {"cp", "mv", "tee", "dd", "truncate", "install", "rsync", "ln", "patch", "unzip", "tar", "curl", "wget",
                "base64", "openssl", "printf", "sponge"}
# git config keys whose value is a program git runs, or that change which config or hooks apply.
PROGRAM_KEY = re.compile(r"(?i)^(?:core\.fsmonitor|core\.hookspath|core\.editor|core\.pager|core\.sshcommand|"
                         r"core\.askpass|core\.gitproxy|core\.worktree|sequence\.editor|diff\.external|"
                         r"diff\..+\.(?:command|textconv)|filter\..+|merge\..+\.driver|credential\..*helper|"
                         r"gpg\..*program|alias\..+|include\..+|includeif\..+|uploadpack\..+|receive\..+|"
                         r"remote\..+\.(?:uploadpack|receivepack|vcs)|protocol\..+|ssh\.variant|init\.templatedir)$")
# Word classes the text checks below are built from. Hook skips: settings and variables that
# move or add to git's hooks and config. Uploads: commands that send commits with no pre-push hook.
_HOOK_WORDS = r"hookspath|core\.hooks|include\.path|includeif|GIT_CONFIG"
_UPLOAD_WORDS = r"send-pack|http-push|receive-pack|(?<![\w-])remote-(?:ext|fd)\b|git-remote-"
# Program settings: config keys whose value git runs later on its own (_program_setting).
_PROGRAM_WORDS = (r"core\.(?:pager|editor|fsmonitor|sshcommand|askpass|gitproxy)\b|sequence\.editor|diff\.external|"
                  r"\.textconv\b|filter\.[\w.-]+\.(?:clean|smudge|process)\b|merge\.[\w.-]+\.driver\b")
# Text that runs git to write a commit or skip its hook, in an argument of a program this hook
# does not model (awk system(), vim -c "!...", a tool's own option): the command gets the full gate.
RAW_GIT = re.compile(r"(?is)\bgit\b.*\b(?:commit|merge|cherry-pick|rebase|am|update-ref|commit-tree|pull|reset|stash|"
                     r"revert|push)\b|" + _UPLOAD_WORDS + r"|--no-verify|hookspath|AI_HYGIENE_SKIP")
# Programs that only print or match their arguments: text in them is data.
TEXT_SAFE = {"echo", "printf", "grep", "egrep", "fgrep", "rg", "ag", "ack", "cat", "less", "more", "head", "tail",
             "wc", "sort", "uniq", "man", "which", "type", "test", "[", "true", "false", "ls", "jq", "cut", "tr",
             "column", "diff", "cmp", "file", "stat", "pwd", "date", "basename", "dirname", "realpath", "read",
             "export", "local", "declare", "set", "unset", "shift", "return", "exit", "cd", "pushd", "popd", "wait"}
# Text that takes untracked files into a commit: with it, an unreadable command's check covers them.
UNTRACKED_TEXT = re.compile(r"\badd\b[^;&|]*(?:\s-[A-Za-z]*[Af]|\s--all|\s--force|\s\.(?:\s|$|/)|\s:/|\s\*)|"
                            r"\bstash\b[^;&|]*(?:\s-[A-Za-z]*[ua]\b|--include-untracked|--all)")
# Programs that fake a terminal, the way to answer the owner's prompts.
PTY_PROGRAMS = {"script", "expect", "unbuffer", "pty", "empty", "socat", "ptyrun", "zpty", "tmux", "screen",
                "autoexpect", "dtach", "abduco"}
CODE_FLAGS = {"-c", "-e", "-E", "--eval", "-r", "-p", "--print"}
# Inline code that may start git: the hook treats it as unreadable.
CODE_SIGNAL = re.compile(r"(?i)git|commit|subprocess|system|exec|spawn|popen|child_process|shell|`")
GIT_NAME = re.compile(r"^git(?:-[a-z][a-z0-9-]*)?$")
# Git commands that change the index in ways the hook does not replay. A branch switch is left
# out: it carries staged changes along, and holding back `git checkout -b x && git commit` helps nobody.
INDEX_COMMANDS = {"rm", "mv", "reset", "restore", "stash", "apply", "update-index",
                  "read-tree", "merge", "pull", "cherry-pick", "revert", "rebase", "am"}
# Git's own commands. An alias can never take one of these names, so only another word after
# `git` can be an alias.
BUILTINS = INDEX_COMMANDS | {
    "commit", "add", "stage", "status", "log", "diff", "show", "push", "fetch", "branch", "checkout", "switch",
    "tag", "remote", "config", "grep", "ls-files", "ls-tree", "rev-parse", "rev-list", "init", "clone", "blame",
    "describe", "worktree", "submodule", "notes", "reflog", "shortlog", "clean", "commit-tree", "help", "version",
    "gc", "bisect", "cat-file", "for-each-ref", "symbolic-ref", "var", "whatchanged", "archive", "format-patch",
    "send-email", "range-diff", "maintenance", "sparse-checkout", "difftool", "mergetool", "lfs", "update-ref",
    "write-tree", "mktree", "hash-object", "replace", "filter-branch", "fast-import", "fast-export", "mktag",
    "merge-tree", "merge-file", "merge-base", "name-rev", "show-ref", "verify-commit", "repack", "prune", "fsck",
    "send-pack", "http-push"}
# Git commands that write commits or move branches without the pre-commit hook.
WRITERS = {"merge", "pull", "cherry-pick", "revert", "rebase", "am", "commit-tree", "update-ref", "write-tree",
           "mktree", "read-tree", "update-index", "replace", "filter-branch", "fast-import", "symbolic-ref",
           "filter-repo", "subtree", "push", "send-pack", "http-push"}
# Git commands that upload commits. push runs the pre-push hook; send-pack and http-push run no
# hook at all, so the commits they send are judged here or the command is held.
PUSHERS = {"push", "send-pack", "http-push"}
# Words that upload commits or skip or move git's hooks. Inside something the hook cannot read
# (an inner shell with variables, xargs, inline code, a pipe into a shell) any of them holds the
# command: what they do there cannot be judged. Elsewhere they are read as usual.
DANGER_TEXT = re.compile(r"(?i)\bpush\b|" + _UPLOAD_WORDS + "|" + _HOOK_WORDS + "|" + _PROGRAM_WORDS + r"|--no-ver|(?:^|[\s/'\"=:])\.git(?:/|\s|$)")
# A push that is a subcommand of a program that is not git (an image or chart upload): no commits.
OTHER_PUSH = re.compile(r"(?i)\b(?:docker|podman|buildah|helm|skopeo|crane)\s+(?:-[^\s;&|]*\s+)*push\b")
# The same in a file a command runs (a script, a Makefile recipe, a package.json script), where
# they hold the command. A push there is left to the pre-push hook when it is present (FILE_PUSH;
# Makefile and justfile recipes are read as commands instead): a bare "push" is common in such
# files (array.push, docker push), so only one that follows git counts.
FILE_SKIP = re.compile(r"(?i)" + _UPLOAD_WORDS + "|" + _HOOK_WORDS + "|" + _PROGRAM_WORDS + r"|--no-ve[\w-]*|\.git/+(?:hooks|config)\b")
FILE_PUSH = re.compile(r"(?i)\bgit\b[^\n;|&]{0,200}\bpush\b")
# filter-branch options whose value is a command string, read as a command (see _Reader.payloads).
FILTER_OPTIONS = {"--env-filter", "--tree-filter", "--index-filter", "--parent-filter", "--msg-filter",
                  "--commit-filter", "--tag-name-filter", "--setup"}
# git config keys and environment variables whose value is a command git runs.
COMMAND_KEY = re.compile(r"(?i)^(?:core\.(?:editor|pager|sshcommand|askpass|fsmonitor|gitproxy)|sequence\.editor|"
                         r"pager\..+|diff\.external|diff\..+\.(?:command|textconv)|filter\..+\.(?:clean|smudge|process)|"
                         r"merge\..+\.driver|credential\..*helper|gpg\.(?:.+\.)?program|(?:diff|merge)tool\..+\.cmd|"
                         r"remote\..+\.(?:receivepack|uploadpack))$")
# Options whose value is a program git runs (clone -u, fetch --upload-pack, push --receive-pack,
# grep -O, which runs it on the files it finds).
PROGRAM_OPTIONS = {"clone": ("-u", "--upload-pack"), "fetch": ("--upload-pack",), "pull": ("--upload-pack",),
                   "ls-remote": ("--upload-pack", "--exec"), "push": ("--receive-pack", "--exec"),
                   "send-pack": ("--receive-pack", "--exec"), "archive": ("--exec",),
                   "grep": ("-O", "--open-files-in-pager")}
COMMAND_ENV = ("GIT_EDITOR", "GIT_SEQUENCE_EDITOR", "GIT_PAGER", "GIT_SSH_COMMAND", "GIT_EXTERNAL_DIFF", "GIT_ASKPASS",
               "EDITOR", "VISUAL")
# Words in a script that name another file it runs or includes, read in turn.
FILE_REF = re.compile(r"(?:^|[\s\"'=(:;,])((?:~|\.{1,2})?/?[\w.@+-]+(?:/[\w.@+-]+)+|"
                      r"[\w.@+-]+\.(?:sh|bash|zsh|mk|make|py|js|mjs|cjs|ts|rb|pl|php|lua|ya?ml|just))(?=$|[\s\"';)&|,])",
                      re.M)
INCLUDE_LINE = re.compile(r"(?m)^\s*(?:-?include|sinclude|import)\s+([^\n#]+)")
# Settings that decide what a push with no refspec sends.
PUSH_CONFIG_KEY = re.compile(r"(?i)^(?:remote\..+\.(?:push|mirror)|push\.default|remote\.pushdefault|"
                             r"branch\..+\.(?:pushremote|remote))$")
CURRENT_BRANCH = re.compile(r"\$\(\s*git\s+(?:branch\s+--show-current|rev-parse\s+--abbrev-ref\s+HEAD|"
                             r"symbolic-ref\s+--short\s+HEAD)\s*\)")
ECHO_WORD = re.compile(r"\$\(\s*echo\s+([\w.,:/@+=-]+)\s*\)")
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
VARIABLE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
# What only the owner decides, in a terminal: accepting a finding, the ledger itself, and the
# switches that turn the gate down for a repository.
# OWNER_GLOBAL acts beyond one repository (the gate's own switches and records, where the gate
# lives, a fake terminal) and holds even in an excluded repository; OWNER_LOCAL is about the
# repository the command works in. gate-excluded may only be asked, with no argument but --cached.
OWNER_GLOBAL = (r"harness-exclude|harness\.off|\.ai-rules/(?:trusted|team\b)|\bharness\s+(?:un)?(?:trust|team)\b|AI_GATE_BYPASS"
                r"|\b(?:AI_RULES_HOME|GIT_EXEC_PATH)[ \t]*=|\b(?:export|declare|typeset|readonly|local|unset|env)\b[^;&|\n]*\b(?:AI_RULES_HOME|GIT_EXEC_PATH)\b"
                r"|\bopenpty\b|\bforkpty\b|\bimport\s+pty\b|\bpty\.spawn\b|\bnode-pty\b")
OWNER_LOCAL = r"\breview\b.*--(?:accept|repair)|review-ledger|repair-ledger|ai-dotfiles-(?:approved|pushed)"
OWNER_ONLY = re.compile(r"(?is)" + OWNER_GLOBAL + "|" + OWNER_LOCAL)
# Asked with an argument other than --cached; read on the command as written, where the end of
# a simple command shows.
GATE_EXCLUDED_ARGS = re.compile(r"(?i)gate-excluded['\"]?(?![ \t]*(?:['\"]?--cached['\"]?[ \t]*)?(?:$|[;&|)\n]))")
OWNER_ONLY_GLOBAL = re.compile(r"(?is)" + OWNER_GLOBAL)
# A write of any kind: a redirection into a file, or a program or flag that changes files (find
# with -delete or -exec, xargs, an interpreter).
WRITE_WORD = re.compile(r"(?:^|[\s;&|(])(?:rm|rmdir|mv|cp|ln|tee|touch|truncate|dd|install|chmod|chown|chflags|xattr|"
                        r"unlink|shred|sed|gsed|nano|emacs|patch|sponge|xargs|rsync|tar|unzip|curl|wget|open|"
                        + _INTERPRETER_WORDS + "|" + _SHELL_WORDS + r")\b|>|"
                        r"\bfind\b[^;&|]*\s-(?:delete|exec|execdir|ok|okdir|fprint\w*)\b")
# Text that names what only the owner changes: the shared folder, the gate's records in a git
# folder, Claude Code's settings and hooks, the git hook templates, the global git config, and a
# git folder's config and hooks.
OWNER_HOME = r"ai-rules|\.claude/(?:settings|hooks)|git-templates|\.gitconfig|\.config/git\b"
OWNER_TEXT = re.compile(r"(?i)" + OWNER_HOME + r"|ai-dotfiles-|\.git/+(?:config|hooks|info)\b|\bcd\s+\S*\.git(?:/|\s|$|;|&)")
OWNER_TEXT_GLOBAL = re.compile(r"(?i)" + OWNER_HOME)
# A word built from a variable or a substitution whose literal tail is a git hook, a hooks folder,
# a git folder's config or a gate record, a ".gi" piece next to one, or a git folder path asked
# of git: in a write, it may well point into a git folder. (A hook removed some other way is
# caught by the missing-hooks check, _unexpected_hooks_path.)
GIT_FOLDER_TAIL = re.compile(r"(?i)[$`)}][^\s;&|]*/+(?:hooks/+(?:pre-|post-|commit-msg|reference-transaction|"
                             r"applypatch|prepare-commit-msg|update|fsmonitor|[$`])|hooks(?![\w/-])|"
                             r"config(?:\s|$|[;&|]))|[$`)}][^\s;&|]*ai-dotfiles-|\.gi[$`'\"%{]|"
                             r"\brev-parse\b[^;&|\n]*--git-(?:path|dir|common-dir)\b")
# Settings that move git's hooks or the templates new repositories get them from: held whatever
# the rest of the command does. A commit's own --template (a message template) is not one.
# Config includes and every config-file environment variable (GIT_CONFIG, _GLOBAL, _SYSTEM, the
# numbered _COUNT/_KEY_n/_VALUE_n form, _PARAMETERS) can name a file that sets core.hooksPath.
HOOK_SETTING = re.compile(
    r"(?i)hookspath|init\.templatedir|include(?:if\.[^\s=]*)?\.path|GIT_TEMPLATE_DIR|GIT_CONFIG\w*|"
    r"(?<!\S)--template(?:=|\s|$)"
)
# HOME and XDG_CONFIG_HOME pick the global git config file, so setting them for git (or for a
# program that may run git) chooses which hooks path applies.
CONFIG_HOME = re.compile(r"(?:^|[\s;&|(])(?:HOME|XDG_CONFIG_HOME)=")
# Environment set from a substitution where it can change a variable's name: export, declare,
# env and the like with a word that starts with $ or holds a command substitution, and set -a,
# which exports whatever a sourced file names. A literal NAME=$value prefix cannot rename itself.
DYNAMIC_ENV = re.compile(r"(?:^|[\s;&|(])(?:export|declare|typeset|readonly|local|env)(?=\s)[^;&|\n]*?"
                         r"(?:\s[\"']*(?:\$|`)|\$\(|`)|(?:^|[\s;&|(])set\s+(?:-[A-Za-z]*a\b|-o\s+allexport\b)")
# Words that start git or a program that may run it, for the two checks above.
MAY_RUN_GIT = re.compile(r"(?:^|[\s;&|(`])(?:git|" + _INTERPRETER_WORDS + "|"
                         + _SHELL_WORDS + r"|eval|source|exec|make|npm|npx|pnpm|yarn|xargs|\.)(?=\s|$)")
# git accepts any unambiguous prefix of a long option: --no-verif, --no-ver.
PUSH_SKIP = re.compile(r"(?is)\bgit\b[^;&|\n]*\bpush\b[^;&|\n]*--no-ve|"
                       r"\bgit\b[^;&|\n]*--no-ve[^;&|\n]*\bpush\b")
# One command that only prints the hooks path setting or searches text for the word: free, so
# hook managers can be debugged. Nothing that runs another command (a substitution, a pipe, a
# redirection, a separator or a new line) can ride along.
READ_HOOK_SETTING = re.compile(
    r"(?i)^\s*(?:(?:echo|grep|egrep)\s[^><;&|$`\\\n\r(){}]*hookspath[^><;&|$`\\\n\r(){}]*|"
    r"git\s+config\s+(?:get\s+)?(?:--(?:get|get-all|global|local|system|worktree|show-origin|show-scope|includes)\s+)*"
    r"core\.hookspath)\s*$")
# Programs that open a terminal window, where a command passes the owner's own-terminal check.
TERMINAL_APPS = re.compile(r"(?i)^(?:terminal|iterm2?|warp|alacritty|kitty|wezterm|ghostty|hyper|tabby|"
                           r"com\.apple\.terminal|com\.googlecode\.iterm2|dev\.warp\.warp-stable)(?:\.app)?/?$")
TERMINAL_FILE = re.compile(r"(?i)\.(?:command|tool|sh|bash|zsh|terminal)$")
_MISSING = object()


def _parse(command, seps=False):
    """[(words, redirections)] for each simple command, None when it does not parse as shell words.
    seps: [(words, redirections, the separator after it)] instead."""
    lex = shlex.shlex(command, posix=True, punctuation_chars="();<>|&\n")
    lex.whitespace = " \t\r"
    # A variable stays part of its word ($o, ${K}Path, "${a[@]}"), and so do refspecs and -c values
    # (a:b, +a:b, x=a,b).
    lex.wordchars += "$@{}[]:+,%^"
    try:
        tokens = _split_operators(list(lex))
    except ValueError:
        return None
    out, words, redirs, i = [], [], [], 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in SEPARATORS:
            if words or redirs:
                out.append((words, redirs, tok) if seps else (words, redirs))
            words, redirs = [], []
        elif tok in REDIRECTS:
            # `2>&1` arrives as "2", ">&", "1": the descriptor before the operator is not a word.
            if words and words[-1].isdigit():
                words.pop()
            redirs.append((tok, tokens[i + 1] if i + 1 < len(tokens) else ""))
            i += 1
        else:
            words.append(tok)
        i += 1
    if words or redirs:
        out.append((words, redirs, "") if seps else (words, redirs))
    return out


_OPERATORS = sorted(SEPARATORS | REDIRECTS, key=len, reverse=True)


def _split_operators(tokens):
    """shlex joins a run of operator characters into one token (");" after a command
    substitution, ")&&"): split such a run into the shell's own operators, longest first."""
    out = []
    for tok in tokens:
        if tok and tok not in SEPARATORS and tok not in REDIRECTS and all(c in "();<>|&\n" for c in tok):
            while tok:
                op = next((o for o in _OPERATORS if tok.startswith(o)), tok[0])
                out.append(op)
                tok = tok[len(op):]
        else:
            out.append(tok)
    return out


def _commit_options(args):
    """{"all", "only", "paths", "dry_run", "no_verify", "from_file"} for the words after `git commit`."""
    take_all, include, dry_run, no_verify, from_file, paths = False, False, False, False, False, []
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
            elif len(name) >= 7 and "--no-verify".startswith(name):     # git takes any unambiguous prefix
                no_verify = True
            elif name == "--pathspec-from-file":
                from_file = True
            if name in COMMIT_VALUE_LONG and "=" not in a:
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
    return {"all": take_all, "only": not include, "paths": paths, "dry_run": dry_run, "no_verify": no_verify,
            "from_file": from_file}


def _writes(sub, args, folder):
    """True when `git sub args` may write a commit or move a branch without the pre-commit hook."""
    if sub in WRITERS:
        return True
    plain = [a for a in args if not a.startswith("-")]
    if sub == "worktree":
        return "add" in plain
    if sub == "reset":
        # Unstaging (`git reset`, `git reset FILE`, `git reset HEAD FILE`) writes nothing; moving
        # the branch to another commit (`git reset --hard stash@{0}`) may.
        before = args[:args.index("--")] if "--" in args else args
        return any(a != "HEAD" and not a.startswith("-") and not os.path.lexists(os.path.join(folder or "/", a))
                   for a in before)
    if sub == "branch":
        return any(a in ("-f", "--force", "-M", "-C", "--move", "--copy") for a in args)
    if sub in ("checkout", "switch"):
        return any(a in ("-B", "-C", "--force-create") for a in args)
    if sub == "fetch" and any(":" in a for a in plain[1:]):
        return True                       # a refspec that names where it stores: judged on its source
    if sub in ("push", "fetch"):
        return bool(plain) and plain[0] in (".", "./")
    if sub == "config":
        if any(a in ("--get", "--get-all", "--get-regexp", "--list", "-l", "--show-origin", "--show-scope", "--get-urlmatch")
               for a in args) or (args[:1] and args[0] in ("get", "list")):
            return False
        keys = [a.split("=", 1)[0] for a in args if not a.startswith("-")]
        return any(PROGRAM_KEY.match(k) for k in keys) or any(k in " ".join(args).lower()
                                                              for k in ("alias.", "hookspath", "include"))
    return False


# Options of the branch-moving commands that take a value in the next word.
TARGET_VALUE = {"merge": {"-m", "-F", "-s", "-X", "--message", "--file", "--strategy", "--strategy-option",
                          "--into-name", "--cleanup"},
                "update-ref": {"-m"}, "cherry-pick": {"-m", "--mainline", "-X", "--strategy-option", "--strategy"},
                "rebase": {"-s", "-X", "--strategy", "--strategy-option", "--exec", "-x"},
                "reset": set(), "checkout": {"--conflict", "--orphan"}, "switch": {"--conflict", "--orphan"},
                "branch": {"-u", "--set-upstream-to"}}
# Git commands that only read: anything else may make the objects or refs a later word names.
READ_ONLY = {"status", "log", "diff", "show", "blame", "ls-files", "ls-tree", "rev-parse", "rev-list", "cat-file",
             "for-each-ref", "show-ref", "describe", "shortlog", "grep", "reflog", "help", "version", "var",
             "whatchanged", "name-rev", "merge-base", "verify-commit", "range-diff", "format-patch", "archive"}


def _targets(sub, args):
    """The words naming the commits whose content a branch-moving command brings onto a branch
    (update-ref's new value, reset's commit, merge's and cherry-pick's commits, rebase's upstream
    and --onto, checkout -B's and branch -f's start point): [] when it brings nothing new, None
    when the command does not move a branch to known commits (the index is judged instead)."""
    if sub == "push":
        # What a push sends: the source side of each refspec, judged like update-ref's new value.
        if any(a in ("--all", "--mirror", "--delete", "-d", "--branches") for a in args):
            return None
        plain, i = [], 0
        while i < len(args):
            a = args[i]
            if a == "--":
                plain.extend(args[i + 1:])
                break
            if a in ("-o", "--push-option", "--repo", "--receive-pack", "--exec"):
                i += 1
            elif not a.startswith("-"):
                plain.append(a)
            i += 1
        # The command reader splits "+a:b" and "HEAD^{}" at their punctuation: glue them back.
        refspecs = []
        for word in plain[1:]:
            if refspecs and (refspecs[-1][-1:] in "+:^@{~" or word[:1] in "+:^@{}~"):
                refspecs[-1] += word
            else:
                refspecs.append(word)
        if not refspecs:
            return ["HEAD"]
        sources = [r.split(":", 1)[0].lstrip("+") for r in refspecs]
        if refspecs[:1] == ["tag"] or any(s.startswith("^") or "*" in s for s in sources):
            return None
        return [s for s in sources if s]
    if sub == "fetch":
        # A source that names a commit here (git fetch . C:refs/remotes/origin/x, or a forged url)
        # is judged as a branch update is; a remote's own ref name names nothing here.
        plain = [a for a in args if not a.startswith("-")]
        specs = [a.lstrip("+") for a in plain[1:] if ":" in a]
        if not specs or any(a.startswith("-") and a not in ("-q", "--quiet", "-v", "--verbose", "-f", "--force",
                                                              "--no-tags", "--prune", "-p") for a in args):
            return None
        return [s.split(":", 1)[0] for s in specs if s.split(":", 1)[0] and "*" not in s]
    if sub not in TARGET_VALUE:
        return None
    values = TARGET_VALUE[sub]
    if any(a in ("--continue", "--abort", "--quit", "--skip", "--stdin", "-d", "--delete", "--edit-todo")
           for a in args):
        return None
    before = args[:args.index("--")] if "--" in args else args
    plain, i, onto = [], 0, []
    while i < len(before):
        a = before[i]
        if a == "--onto" and i + 1 < len(before):
            onto.append(before[i + 1])
            i += 2
            continue
        if a.startswith("--onto="):
            onto.append(a.split("=", 1)[1])
        elif a in values:
            i += 1
        elif not a.startswith("-"):
            plain.append(a)
        i += 1
    if sub == "update-ref":
        return plain[1:2] if len(plain) >= 2 else None
    if sub == "reset":
        return plain[:1] if plain else []
    if sub in ("merge", "cherry-pick"):
        return plain or None
    if sub == "rebase":
        if any(a in ("-i", "--interactive", "-x", "--exec", "-r", "--rebase-merges") or a.startswith("--exec=")
               for a in args):
            return None                   # the todo list or --exec may run anything
        return (onto + plain[:1]) or None
    if sub in ("checkout", "switch"):
        if not any(a in ("-B", "-C", "--force-create") for a in args):
            return None
        return plain[1:2]
    if sub == "branch":
        if any(a in ("-M", "-C", "-m", "-c", "--move", "--copy") for a in args):
            return []                     # a branch renamed or copied holds what it held
        return plain[1:2] if any(a in ("-f", "--force") for a in args) else None
    return None


class _PushConfig:
    """The repository's git config as a push reads it, with the command's own -c settings last."""

    def __init__(self, folder, configs):
        self.values = {}
        r = _git(folder, "config", "-z", "--list")
        if r is not None and r.returncode == 0:
            for entry in r.stdout.split("\0"):
                key, _, value = entry.partition("\n")
                if key:
                    self.values.setdefault(_config_key(key), []).append(value)
        for key, value in configs:
            self.values.setdefault(_config_key(key), []).append(value)

    def all(self, key):
        return self.values.get(_config_key(key), [])

    def last(self, key, default=None):
        found = self.all(key)
        return found[-1] if found else default


def _config_key(key):
    """A config key with its section and variable names in lower case and its subsection as written."""
    first, dot, rest = key.partition(".")
    if not dot:
        return key.lower()
    middle, dot2, last = rest.rpartition(".")
    return "%s.%s.%s" % (first.lower(), middle, last.lower()) if dot2 else "%s.%s" % (first.lower(), rest.lower())


def _true(value):
    return value is not None and value.strip().lower() in ("", "true", "yes", "on", "1")


def _refs(folder, prefix="refs/"):
    r = _git(folder, "for-each-ref", "--format=%(refname)", prefix)
    return None if r is None or r.returncode != 0 else [l for l in r.stdout.splitlines() if l]


def _push_targets(folder, sub, args, configs, out=None):
    """(words, None): the refs and revisions whose commits a push, send-pack or http-push sends,
    for _judge_targets; branches and tags are left out, since a branch update already judged
    them. (None, why) when what it sends cannot be worked out here."""
    values = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"} if sub == "push" else set()
    plain, flags, repo, i = [], set(), None, 0
    while i < len(args):
        a = args[i]
        if a == "--":
            plain.extend(args[i + 1:])
            break
        if a in values:
            if a == "--repo" and i + 1 < len(args):
                repo = args[i + 1]
            i += 2
            continue
        if a.startswith("--repo="):
            repo = a.split("=", 1)[1]
        elif a.startswith("-"):
            flags.add(a.split("=", 1)[0])
        else:
            plain.append(a)
        i += 1
    if "--stdin" in flags:
        return None, "it reads the refs to send from its input"
    if flags & {"--delete", "-d", "-D"}:
        return [], None
    conf = _PushConfig(folder, configs)
    if sub == "push":
        remote = plain[0] if plain else repo
        refspecs = plain[1:]
        if remote is None:
            branch = _git(folder, "symbolic-ref", "-q", "--short", "HEAD")
            name = branch.stdout.strip() if branch is not None and branch.returncode == 0 else ""
            remote = (conf.last("branch.%s.pushremote" % name) if name else None) or conf.last("remote.pushdefault") \
                or (conf.last("branch.%s.remote" % name) if name else None) or "origin"
    else:
        refspecs = plain[1:]
        remote = None
    if out is not None:
        out["remote"] = remote if sub == "push" else (plain[0] if plain else None)
    # The command reader splits "+a:b" and "HEAD^{}" at their punctuation: glue them back.
    glued = []
    for word in refspecs:
        if glued and (glued[-1][-1:] in "+:^@{~" or word[:1] in "+:^@{}~"):
            glued[-1] += word
        else:
            glued.append(word)
    refspecs = glued
    if "--mirror" in flags or (sub == "push" and not refspecs and remote and _true(conf.last("remote.%s.mirror" % remote))):
        found = _refs(folder)
        if found is None:
            return None, "git did not list the refs a mirror push sends"
        return [r for r in found if not r.startswith(("refs/heads/", "refs/tags/"))], None
    if flags & {"--all", "--branches"}:
        return [], None
    if not refspecs and sub == "push":
        refspecs = conf.all("remote.%s.push" % remote) if remote else []
        if not refspecs:
            default = (conf.last("push.default") or "simple").strip().lower()
            return ([] if default in ("nothing", "matching") else ["HEAD"]), None
    if not refspecs:
        # send-pack and http-push with no ref send the refs both sides have: any of them.
        found = _refs(folder)
        if found is None:
            return None, "git did not list the refs it may send"
        return [r for r in found if not r.startswith(("refs/heads/", "refs/tags/"))], None
    words, j = [], 0
    while j < len(refspecs):
        spec = refspecs[j].lstrip("+")
        j += 1
        if spec == "tag" and j < len(refspecs):
            words.append("refs/tags/" + refspecs[j])
            j += 1
            continue
        if spec.startswith("^"):
            return None, "a negative refspec"
        source = spec.split(":", 1)[0]
        if not source:
            continue                      # ":dst" deletes, ":" sends the matching branches
        if "*" in source:
            found = _refs(folder)
            if found is None:
                return None, "git did not list the refs a wildcard refspec sends"
            head, _, tail = source.partition("*")
            words.extend(r for r in found if r.startswith(head) and r.endswith(tail)
                         and not r.startswith(("refs/heads/", "refs/tags/")))
            continue
        words.append(source)
    return words, None


class _Reader:
    """Walks a shell command and lists what it may do to commits: actions of kind "commit" (a
    git commit the hook can read), "write" (another git command that may write a commit or move
    a branch), "patch" (git am or apply, with the files it reads) and "opaque" (something that
    may run git in a way the hook cannot read: eval, a shell reading a variable or stdin, a
    variable as the program, xargs, inline code...)."""

    def __init__(self, cwd, aliases):
        self.cwd = cwd
        self.folder = cwd
        self.vars = {"PWD": cwd, "HOME": os.path.expanduser("~")}
        self.exported = {}
        self.aliases = aliases
        self.alias_cache = {}
        self.actions = []
        self.adds = []
        self.adds_opaque = False
        self.other = []
        self.moved = False
        self.functions = set()
        self.hashed = {}
        self.wrote = False
        self.unreadable = False
        self.created = []
        self.words = []
        self.dynamic = False              # an earlier step may make the objects or refs a later word names
        self.env_unknown = False          # an earlier step sets environment variables the hook cannot read
        self.push_config = False          # an earlier step changes what a push with no refspec sends
        self.from_input = False           # inside xargs, find -exec or parallel: more arguments come from input
        self.elsewhere = False            # inside submodule foreach: the repository is each submodule
        self.files_read = set()
        self.construct = ""               # the words of the command being read, and of any piped into it
        self.pipe_text = ""
        self.pipe_programs = []           # the programs piped into the command being read
        self.in_file = False              # reading a command from a file (a recipe, a package.json script)
        self.reach = []                   # where each git command runs: folder, git_dir, work_tree, env
        self.texts = []                   # every command string read: the command, inner shells, aliases

    def expand(self, word):
        """word with $NAME and ${NAME} filled in from what the command set, or None when it holds
        an expansion the hook cannot know (a command substitution, $@, an unset variable)."""
        if "$" not in word and "`" not in word:
            return word
        if "`" in word:
            return None
        out = VARIABLE.sub(lambda m: self.vars.get(m.group(1) or m.group(2), "\0"), word)
        return None if "\0" in out or "$" in out else out

    def override(self, why):
        """A visible way around the git hooks that the hook reads only after filling in variables."""
        self.actions.append({"kind": "override", "why": why, "folder": self.folder, "env": {}})

    def run(self, command, depth=0):
        # Substitutions whose output is known: the current branch's name, asked of git where the
        # command runs, names what HEAD does, and $(echo word) is the word.
        command = ECHO_WORD.sub(r"\1", CURRENT_BRANCH.sub("HEAD", command))
        self.texts.append(command)
        if depth > 4:
            self.opaque()
            return
        parsed = _parse(command, seps=True)
        if parsed is None:
            # bash would not run what shlex cannot split either, unless it is shell syntax shlex
            # does not know; anything that looks like it starts git counts as unreadable.
            if re.search(r"git|eval|\$|`|\bsh\b|bash|zsh", command):
                self.opaque()
            return
        pipe, programs = [], []
        for words, redirs, sep in parsed:
            if words:
                self.pipe_text, self.pipe_programs = " ".join(pipe), programs
                self.simple(words, redirs, depth)
            piped = sep in ("|", "|&")
            pipe = pipe + words + [t for _, t in redirs] if piped else []
            programs = programs + [w for w in words if not ASSIGNMENT.match(w)][:1] if piped else []

    def simple(self, words, redirs, depth):
        self.words.extend(words)
        self.words.extend(t for op, t in redirs if op in (">", ">>", ">|", "&>", "&>>", "<>"))
        if any(op in (">", ">>", ">|", "&>", "&>>", "<>") and target not in ("/dev/null", "/dev/stderr", "/dev/stdout")
               and not target.isdigit() and target != "-" for op, target in redirs):
            self.wrote = True
        env, i = {}, 0
        while i < len(words) and ASSIGNMENT.match(words[i]):
            name, _, value = words[i].partition("=")
            env[name] = self.expand(value)
            i += 1
        if i == len(words):
            for name, value in env.items():
                if value is None:
                    self.vars.pop(name, None)
                else:
                    self.vars[name] = value
                if name.startswith("GIT_") or name == "CDPATH":
                    self.exported[name] = value
            return
        self.command(words[i:], env, redirs, depth)

    def unread(self, word, where, why=None):
        """A word that uploads commits or skips git's hooks, somewhere the hook cannot read (why:
        another reason what git does here cannot be read)."""
        if not any(a["kind"] == "unread" for a in self.actions):
            self.actions.append({"kind": "unread", "folder": self.folder or self.cwd, "env": {}, "why": why or (
                "\"%s\" (which uploads commits or skips or moves git's hooks) appears in %s, where the commit gate "
                "cannot read what it does" % (_plain(word.strip(), 40), where))})

    def blind(self, word, sub=False):
        """A program word, or git's subcommand word (sub), that the hook cannot read: a variable, a
        substitution, an array, a function's "$@". It may be git with any subcommand, send-pack
        (which runs no hook) included, so it holds when it is git's subcommand, or when git or a
        command substitution appears anywhere in what is read; else it is unreadable as usual."""
        if sub or re.search(r"\bgit\b|\$\(|`|\[[@*]\]", "\n".join(self.texts)):
            self.unread(word, "", "git may run here with a %s built by a variable, a substitution, an array or a "
                        "function's arguments (%s), which could be any git command, send-pack included, so the "
                        "commit gate cannot read what it does" % ("subcommand" if sub else "program", _plain(word, 60)))
        self.opaque()

    def made_code(self, here):
        """A shell or interpreter that runs code another program makes (base64 -d | sh, echo "$x" |
        sh, bash <<< "$x"): what that code is cannot be read, so it is held. Code from echo of
        plain words or from a file (cat up.sh | sh) is read as usual, and an installer fetched
        from a URL (curl ... | sh) stays unreadable as before."""
        makers = [os.path.basename(p) for p in self.pipe_programs if os.path.basename(p) not in ("echo", "printf", "cat")]
        if makers and not re.search(r"\w://", self.pipe_text) or any(self.expand(t) is None for t in [self.pipe_text] + list(here)):
            self.unread("", "", "a shell or interpreter runs code that %s makes, which the commit gate cannot read"
                        % _plain(makers[0] if makers else "a variable or a substitution", 60))

    def opaque(self, folder=_MISSING, narrow=False, text=None):
        self.unreadable = self.unreadable or not narrow
        self.dynamic = True
        found = DANGER_TEXT.search(OTHER_PUSH.sub(" ", self.construct if text is None else text))
        if found:
            self.unread(found.group(0), _plain(self.construct, 160))
        elif text is None:
            # A file the unreadable part names (cat up.sh | sh, sh -c "$(cat cmd)") may be its code.
            for word in list(dict.fromkeys(re.findall(r"[\w./~@+-]+", self.construct)))[:64]:
                if ("/" in word or "." in word) and word not in (".", "..") and os.path.isfile(
                        os.path.join(self.folder or self.cwd, os.path.expanduser(word))):
                    self.script(word, depth=1)
        self.actions.append({"kind": "opaque", "folder": self.folder if folder is _MISSING else folder, "env": {}})

    def _pipe_may_run_git(self):
        """True when what is piped into a shell names git or comes from files (a pattern included)
        that mention git."""
        import glob
        # Typed text in the pipe is read as a command already; only the files it names are looked into.
        text = self.pipe_text or ""
        for word in re.findall(r"[\w./~@*?\[\]+-]+", text)[:64]:
            for one in glob.glob(os.path.join(self.folder or self.cwd, os.path.expanduser(word)))[:16]:
                data = safefs.read_small(one, 1 << 20)
                if data is not None and b"git" in data:
                    return True
        return False

    def _made_here(self, path, task_file=False):
        """True when the command names the missing script more than once: it is made, copied,
        moved or linked there and then run. A file an npm script names that is simply absent is not."""
        text = getattr(self, "command_text", "") or ""
        name = os.path.basename(path.rstrip("/"))
        # A task runner finds its file by name, so one mention (cp x Makefile && make) is enough.
        return bool(name) and len(re.findall(r"(?<![\w.-])%s(?![\w.-])" % re.escape(name), text)) >= (1 if task_file else 2)

    def _made_from_git_text(self):
        """True when the command, or a file it names, mentions git: a script it makes from them
        may run git. A helper written and run in one go without git passes."""
        text = getattr(self, "command_text", "") or ""
        if "git" in text or "$" in text or "`" in text or re.search(
                r"\\[0-7xu]|\b(?:curl|wget|base64|xxd|openssl|rev|tr|sed|awk|perl|python\d*|ruby|node|gzip|zcat|tar|unzip)\b", text):
            return True
        for word in re.findall(r"[\w./~@+-]+", text)[:64]:
            data = safefs.read_small(os.path.join(self.folder or self.cwd, os.path.expanduser(word)), 1 << 20)
            if data is not None and (b"git" in data or len(data) >= 1 << 20):
                return True
        return False

    def script(self, path, shell=False, depth=0, targets=None):
        if depth == 0 and any(c in path for c in "*?["):
            # A pattern names the script: read every file it matches; matching none, it is unread.
            import glob
            found = sorted(glob.glob(os.path.join(self.folder or self.cwd, os.path.expanduser(path))))[:16]
            if not found:
                self.unread("", "", "%s matches no file yet, so the commit gate cannot read what it runs" % _plain(path, 80))
            for one in found:
                self.script(one, shell, depth, targets)
            return
        if re.match(r"/(?:dev|proc)/", os.path.join(self.folder or self.cwd, path)) and depth == 0:
            # /dev/stdin, /dev/fd/N: the script comes from a stream the reader cannot see.
            self.unread("", "", "%s is a stream, so the commit gate cannot read what it runs" % _plain(path, 80))
            return
        """A script file the command runs, or a task runner's file (targets: the make or just
        targets asked for). A word in it that uploads commits or skips git's hooks holds the
        command, and so does one in a file it names; a shell script that names git is
        unreadable. depth > 0: a file named from another, read for those words only."""
        full = os.path.realpath(os.path.join(self.folder or self.cwd, os.path.expanduser(path)))
        if full in self.files_read or len(self.files_read) >= 32:
            return
        self.files_read.add(full)
        data = safefs.read_small(full, (1 << 20) if depth == 0 else (1 << 18))
        if data is None and depth == 0 and os.path.isfile(full) and (targets is not None or any(
                os.path.basename(path) in files for files in TASK_RUNNERS.values())):
            # A task runner's file too large to read: what it runs cannot be read (a big bundle
            # run with node or a program is not a task file).
            self.unread(path, "", "%s is too large or cannot be read, so the commit gate cannot tell what it runs"
                        % _plain(path, 80))
            return
        if data is None and depth == 0 and not os.path.exists(full) and self._made_here(path, targets is not None) \
                and self._made_from_git_text():
            # Made, copied or moved by an earlier part of the same command from text that names
            # git: what it runs cannot be read now, so it is held like any unread script.
            self.unread("", "", "%s does not exist yet when the command is checked, so the commit gate "
                        "cannot read what it runs" % _plain(path, 80))
            return
        if data is None or b"\0" in data[:8192]:
            return
        text = data.decode("utf-8", "replace")
        commands = []
        if targets is not None:
            text, commands = self.recipes(full, text, targets)
        found = FILE_SKIP.search(text)
        if found:
            self.unread(found.group(0), _plain(path, 160))
            return
        # A script gets the same owner-file look as a typed command: "bash s.sh" must not reach
        # what "rm ~/.ai-rules/..." typed at the prompt cannot.
        refused = owner_only(text[:200000], os.path.dirname(full))
        if refused:
            self.unread("", "", "%s: %s" % (_plain(path, 160), refused))
            return
        # A push in a recipe is run below as a command and judged like a typed one; one in a
        # script is left to the pre-push hook (run_checks holds it when that hook is missing).
        if targets is None and FILE_PUSH.search(text):
            self.actions.append({"kind": "push", "sub": "push", "scripted": True, "folder": self.folder or self.cwd,
                                 "env": {}, "why": "%s runs git push in a way the commit gate does not read in "
                                 "advance" % _plain(path, 160)})
        if depth < 3:
            refs = FILE_REF.findall(text) + [w for line in INCLUDE_LINE.findall(text) for w in line.split()] + \
                re.findall(r"(?:\bcat\s+|<\s*)([\w./~@+-]+)", text)
            for ref in list(dict.fromkeys(refs))[:64]:
                for base in (os.path.dirname(full), self.folder or self.cwd):
                    candidate = os.path.join(base, os.path.expanduser(ref.strip("'\"")))
                    if os.path.isfile(candidate):
                        self.script(candidate, depth=depth + 1)
                        break
        for line in commands:             # each recipe line is read as a command run in the file's folder
            self.nested(os.path.dirname(full), self.run, line, depth + 1, in_file=True)
        if depth or not shell and not (path.endswith(".sh") or not data.startswith(b"#!")
                                       or re.match(rb"#![^\n]*\b(?:ba|z|da|k|mk|a)?sh\b", data)):
            return
        if b"git" in data:
            self.opaque(text="")

    def recipes(self, full, text, targets):
        """(text, commands): the part of a Makefile or justfile that the named targets run (their
        recipes and those of what they depend on, the variable lines, and included files) and
        those recipe lines as commands. The whole text and no commands when a target is not found
        as a plain rule and a pattern rule may make it; a None target runs no recipe."""
        import glob
        defs = dict(re.findall(r"(?m)^[ \t]*([A-Za-z_][\w.-]*)[ \t]*[:?+]?=[ \t]*([^\n$]*?)[ \t]*$", text))
        for line in INCLUDE_LINE.findall(text):
            # $(wildcard mk/*.mk) and $(MK)/up.mk are globbed with what they can be read as; a
            # part that cannot be read matches any name, and a word that is nothing else is skipped.
            line = re.sub(r"\$[({]wildcard\s+([^)}]*)[)}]", r"\1", line)
            line = re.sub(r"\$[({]([A-Za-z_][\w.-]*)[)}]", lambda m: defs.get(m.group(1), "*"), line)
            for word in re.sub(r"\$[({][^)}]*[)}]", "*", line).split()[:16]:
                word = word.strip("'\"")
                if word.strip("*/"):
                    if sum(map(word.count, "*?[")) > 2:
                        # Each wildcard may multiply the folders walked: past two, reading them
                        # could outlast the hook, so what the file includes cannot be read.
                        self.unread(word, "", "%s includes files by a pattern too wide to read in time (%s)"
                                    % (_plain(full, 80), _plain(word, 60)))
                        continue
                    if _DEADLINE and time.monotonic() > _DEADLINE[0]:
                        raise OutOfTime()
                    for name in sorted(glob.glob(os.path.join(os.path.dirname(full), word)))[:16]:
                        extra = safefs.read_small(name, 1 << 18)
                        if extra is not None and b"\0" not in extra[:8192]:
                            text += "\n" + extra.decode("utf-8", "replace")
        rules, other, current = {}, [], None
        for line in text.splitlines():
            if line[:1] in ("\t", " ") and current is not None:
                rules[current][1].append(line)
                continue
            m = re.match(r"^([^\s:=#][^:=#]*?)\s*::?(?!=)\s*([^=]*)$", line)
            if m and not line.startswith(("export ", "include ", "-include ")):
                deps = m.group(2).split("#")[0].split()
                names = m.group(1).split()
                for name in names:
                    rules.setdefault(name, ([], []))[0].extend(deps)
                current = names[0] if names else None
                for name in names[1:]:
                    rules[name] = rules[current]
                continue
            current = None
            if not INCLUDE_LINE.match(line):
                other.append(line)
        wanted = list(targets) or [next((n for n in rules if not n.startswith(".")), None)]
        out, seen, commands = list(other), set(), []
        while wanted:
            name = wanted.pop()
            if name is None or name in seen:
                continue
            seen.add(name)
            if name not in rules:
                if os.path.exists(os.path.join(os.path.dirname(full), name)) or "justfile" not in full.lower() \
                        and not any("%" in n or "$" in n for n in rules):
                    continue              # a file that is already there, or no make rule makes it (make fails)
                return text, []
            out.extend(rules[name][1])
            commands.extend(rules[name][1])
            wanted.extend(d.split(":")[-1] for d in rules[name][0] if not d.startswith("$"))
        # The recipe lines, with the variables the file sets filled in, as the commands they run;
        # one whose program is still a variable (set by $(shell ...)) is only scanned above.
        defs = dict({"MAKE": "make", "CC": "cc", "CXX": "c++", "RM": "rm -f", "AR": "ar"}, **defs)
        run = []
        for line in commands:
            for _ in range(3):
                line = re.sub(r"\$[({]([A-Za-z_][\w.-]*)[)}]", lambda m: defs.get(m.group(1), m.group(0)), line)
            line = line.strip().lstrip("@+-").replace("$$", "$")
            if line and not re.match(r"[^\s]*\$[({]", line):
                run.append(line)
        return "\n".join(out), run

    def nested(self, folder, call, *args, **flags):
        """call(*args) with the folder (and any flag attributes) set for its length."""
        saved = (self.folder, self.moved, self.wrote) + tuple(getattr(self, k) for k in flags)
        self.folder = folder
        for k, v in flags.items():
            setattr(self, k, v)
        try:
            call(*args)
        finally:
            self.folder, self.moved, self.wrote = saved[:3]
            for k, v in zip(flags, saved[3:]):
                setattr(self, k, v)

    def runner(self, name, rest, env, redirs, depth):
        """xargs, find -exec, parallel...: the command they run is read for what it names, with
        the note that more arguments come from their input."""
        starts = [j for j, w in enumerate(rest) if GIT_NAME.match(os.path.basename(w))
                  or os.path.basename(w) in SHELLS or w in ("env", "eval") or w in WRAPPERS]
        if not starts:
            return
        inner = rest[starts[0]:]
        for stop in (";", "+", "\\;", ":::", "::::"):
            if name in ("find", "fd", "parallel") and stop in inner:
                inner = inner[:inner.index(stop)]
        construct = self.construct
        self.nested(self.folder, self.command, inner, env, [], depth + 1, from_input=True)
        self.construct = construct

    def package_scripts(self, path, runner, rest, depth):
        """npm, yarn, pnpm or bun: the package.json scripts the command runs are read as commands."""
        data = safefs.read_small(path, 1 << 20)
        if data is None:
            if os.path.isfile(path):
                self.script(path, shell=True)     # too large, or a link: read as a task file
            return
        try:
            scripts = json.loads(data.decode("utf-8", "replace")).get("scripts") or {}
        except (ValueError, AttributeError):
            scripts = None
        if not isinstance(scripts, dict):
            self.script(path, shell=True)
            return
        valued = ("--prefix", "-C", "--dir", "--cwd", "--workspace", "-w", "--filter", "-F")
        words = [w for j, w in enumerate(rest) if not w.startswith("-") and not (j and rest[j - 1] in valued)]
        names = None
        if not words or runner == "npx" or words[0] in NPM_NO_SCRIPTS:
            names = []
        elif words[0] in ("run", "run-script", "rum", "urn"):
            names = words[1:2]
        elif words[0] in ("test", "t", "tst", "start", "stop", "restart", "version"):
            names = [{"t": "test", "tst": "test"}.get(words[0], words[0])]
        elif words[0] in ("install", "i", "ci", "add", "publish", "pack"):
            names = ["install", "prepare", "prepublish", "prepublishOnly", "pack", "publish"]
        elif runner in ("yarn", "pnpm", "bun") and words[0] in scripts:
            names = words[:1]
        if names is None and len(scripts) > 64:
            self.unread(path, "", "this %s command may run any of the %d scripts in %s, too many to read in time"
                        % (runner, len(scripts), _plain(path, 80)))
            return
        selected = list(scripts) if names is None else [k for n in names for k in ("pre" + n, n, "post" + n)]
        for key in selected:
            value = scripts.get(key)
            if isinstance(value, str):
                self.nested(os.path.dirname(path), self.run, value, depth + 1, in_file=True)
        if b"git" in data:
            self.opaque(text="")          # the scripts were read above; this file is not a command line

    def command(self, words, env, redirs, depth):
        self.construct = " ".join(words + [t for _, t in redirs] + [self.pipe_text])
        while words and words[0] in KEYWORDS:
            # "time -p make deploy": time's own options come before the command it times.
            words = words[1:] if words[0] != "time" else list(itertools.dropwhile(lambda w: w.startswith("-"), words[1:]))
        if not words:
            return
        # A function definition: its body is read as if it ran now, and a later call, whose
        # arguments fill in $@ and $1, cannot be read.
        if words[0] == "function" and len(words) > 1:
            self.functions.add(words[1][:-2] if words[1].endswith("()") else words[1])
            self.command(words[3:] if words[2:3] == ["()"] else words[2:], env, redirs, depth)
            return
        if len(words) > 1 and words[1] == "()" or words[0].endswith("()") and len(words[0]) > 2:
            self.functions.add(words[0][:-2] if words[0].endswith("()") else words[0])
            self.command(words[2:] if words[1:2] == ["()"] else words[1:], env, redirs, depth)
            return
        if words[0] in self.functions:
            self.opaque()
            return
        first = self.expand(words[0])
        if first is None or any(c in first for c in "*?["):
            self.blind(words[0])          # the program is a variable, a command substitution or a glob
            return
        if first in self.hashed:
            first = self.hashed[first]
        name, rest = os.path.basename(first), words[1:]
        if name == "hash" and "-p" in rest:
            at = rest.index("-p")
            if at + 2 < len(rest):
                self.hashed[rest[at + 2]] = rest[at + 1]
            self.opaque()
            return
        if name in FILE_WRITERS or (name in ("sed", "gsed", "perl", "ruby") and any(
                a.startswith("-i") or a.startswith("--in-place") or (a.startswith("-") and not a.startswith("--")
                                                                     and "i" in a[1:] and name != "sed")
                for a in rest)) or (name in ("sed", "gsed") and any(a.startswith("-") and "i" in a[1:]
                                                                    and not a.startswith("--") for a in rest)):
            self.wrote = True
        if name not in TEXT_SAFE and name not in SHELLS and name not in WRAPPERS and not GIT_NAME.match(name) \
                and name not in RUNNERS and name not in TASK_RUNNERS and name != "eval" \
                and any(RAW_GIT.search(w) for w in rest):
            self.opaque()
            return
        if name not in SHELLS and name not in WRAPPERS and not GIT_NAME.match(name) and not INTERPRETER.match(name):
            real = self.real_program(first)
            if real and GIT_NAME.match(os.path.basename(real)):
                name = os.path.basename(real)
        if name in ("export", "declare", "typeset", "local", "readonly"):
            for word in rest:
                if ASSIGNMENT.match(word):
                    self.simple([word], [], depth)
                elif "$" in word or "`" in word:
                    self.env_unknown = True   # export ${v}_X=1, export $(printf ...): a name the hook cannot read
            return
        if name in ("cd", "pushd", "popd", "chdir"):
            args = [a for a in rest if not a.startswith("-")]
            self.moved = True
            if name == "popd":
                self.folder = self.cwd
            elif not args:
                self.folder = self.vars["HOME"]
            else:
                target = self.expand(args[0])
                cdpath = "CDPATH" in env or "CDPATH" in self.exported or "CDPATH" in self.vars or os.environ.get("CDPATH")
                if target is not None and cdpath and not target.startswith(("/", "./", "../", "~")) \
                        and target not in (".", ".."):
                    target = None             # CDPATH may send it anywhere
                self.folder = None if target is None or self.folder is None else os.path.normpath(os.path.join(
                    self.folder, os.path.expanduser(target)))
                if self.folder is not None and os.path.isdir(self.cwd) and not os.path.isdir(self.folder) and not any(
                        self.folder == c or self.folder.startswith(c.rstrip("/") + "/") for c in self.created):
                    self.folder = None        # a folder that is not there (yet): which repository is unknown
            return
        if name == "eval":
            if any(self.expand(w) is None for w in rest):
                self.blind(" ".join(rest))
            else:
                self.run(" ".join(rest), depth + 1)
            return
        if name in ("source", ".") and rest and "$" not in rest[0] and "`" not in rest[0]:
            self.script(rest[0], shell=True)
        if name in RUNNERS and any(os.path.basename(w) in TASK_RUNNERS for w in rest):
            # echo deploy | xargs make: the target comes from input the reader cannot see.
            self.unread("", "", "%s runs a task runner with targets the commit gate cannot read" % name)
            return
        if name in RUNNERS:
            self.runner(name, rest, env, redirs, depth)
        if name in ("source", ".", "alias", "hash") or name in RUNNERS:
            if name in ("source", ".") or any(GIT_NAME.match(os.path.basename(w)) or "$" in w or "`" in w
                                              or os.path.basename(w) in SHELLS or w == "eval"
                                              or os.path.basename(w) in TASK_RUNNERS for w in rest):
                # xargs git add: what it adds comes from its input, not from anything untracked.
                self.opaque(narrow=name in RUNNERS and not any(os.path.basename(w) in SHELLS or w == "eval"
                                                               or os.path.basename(w) in TASK_RUNNERS
                                                               or "$" in w or "`" in w for w in rest))
            return
        if name == "env":
            self.env_command(rest, env, redirs, depth)
            return
        if name in WRAPPERS:
            for j, word in enumerate(rest):
                base = os.path.basename(word)
                # Every program class the reader handles bare is read behind a wrapper too, so
                # "nice make deploy" gets the same look as "make deploy".
                if (GIT_NAME.match(base) or base in SHELLS or base in EDITORS or base in TASK_RUNNERS
                        or base in ("eval", "env") or base in RUNNERS or base in WRAPPERS
                        or INTERPRETER.match(base) or "$" in word or "`" in word or "/" in word):
                    self.command(rest[j:], env, redirs, depth)
                    return
            return
        if name in CMD_RUNNING_TOOLS and CMD_RUNNING_TOOLS[name].search(" ".join(rest) + " " + redirs_text(redirs)):
            # awk system(), m4 syscmd and sqlite3 .shell run a command the reader cannot follow.
            self.unread("", "", "%s runs a shell command from its own program text, which the commit gate "
                        "cannot read" % name)
            return
        if name == "busybox" and rest and not rest[0].startswith("-"):
            # busybox <applet> ...: the first word picks the program, as if it were run by name.
            self.command(rest, env, redirs, depth)
            return
        if name in SHELLS:
            flags = [a for a in rest if a.startswith("-") and not a.startswith("--")]
            if any("c" in f[1:] for f in flags):
                at = next(j for j, a in enumerate(rest) if a.startswith("-") and not a.startswith("--") and "c" in a[1:])
                if at + 1 >= len(rest):
                    return
                code = rest[at + 1]
                # Variables in the code are read as unknown, as in any command; the code may also
                # come from a substitution of the outer shell, so it stays unreadable too.
                self.run(code, depth + 1)
                if "$" in code or "`" in code:
                    self.opaque()
                return
            files = [a for a in rest if not a.startswith("-")]
            here = [t for op, t in redirs if op == "<<<"]
            if files:
                self.script(files[0], shell=True)
            elif here and "$" not in here[-1] and "`" not in here[-1]:
                self.run(here[-1], depth + 1)
            else:
                for op, target in redirs:
                    if op == "<" and "$" not in target and "`" not in target:
                        self.script(target, shell=True)
                self.made_code(here)
                if self._pipe_may_run_git():
                    self.unread("", "", "a shell reads its commands from a pipe that may carry git, which the "
                                "commit gate cannot read")
                    return
                self.opaque()             # reads its commands from stdin: a pipe, a here-string, a file
            return
        if name in EDITORS:
            # An editor runs the shell commands after a "!" in its arguments, its input or a file
            # it reads commands from; anything else it may run cannot be read.
            for text in rest + [self.pipe_text] + [t for op, t in redirs if op == "<<<"]:
                for code in re.findall(r"!([^\n!]+)", text):
                    self.run(code.strip(), depth + 1)
            for op, target in redirs:
                if op == "<" and "$" not in target and "`" not in target:
                    self.script(target, shell=True)
            self.opaque()
            return
        bun_task = name == "bun" and rest[:1] != ["-e"] and not any(
            os.path.isfile(os.path.join(self.folder or self.cwd, a)) for a in rest[:2] if not a.startswith("-"))
        if INTERPRETER.match(name) and not bun_task:
            code = None
            for j, a in enumerate(rest):
                if a in CODE_FLAGS and j + 1 < len(rest):
                    code = rest[j + 1]
                    break
                if a[:2] in CODE_FLAGS and len(a) > 2 and not a.startswith("--"):
                    code = a[2:]
                    break
            files = [a for a in rest if not a.startswith("-")]
            if code is not None and CODE_SIGNAL.search(code):
                self.opaque()
            elif code is None and not files and name not in ("awk", "gawk"):
                self.made_code([t for op, t in redirs if op == "<<<"])
                self.opaque()             # code from stdin
            elif code is None and files and name not in ("awk", "gawk"):
                self.script(files[0], shell=True)
            return
        if name in TASK_RUNNERS:
            base = self.folder or self.cwd
            # Options that point the runner at another folder or file (make -C, npm --prefix,
            # pnpm --dir, yarn --cwd, just --justfile, task --taskfile).
            dirs, files = ("-C", "--directory", "--prefix", "--dir", "--cwd", "--working-directory"), \
                ("-f", "--file", "--makefile", "--justfile", "--taskfile", "-t")
            named, j = [], 0
            while j < len(rest):
                opt, eq, value = rest[j].partition("=")
                if opt in dirs + files and (eq or j + 1 < len(rest)):
                    value = value if eq else rest[j + 1]
                    if opt in dirs:
                        base = os.path.join(base, os.path.expanduser(value))
                    else:
                        named.append(value)
                    j += 1 if eq else 2
                    continue
                j += 1
            for found in named or TASK_RUNNERS[name]:
                path = os.path.join(base, found) if not os.path.isabs(found) else found
                if found == "package.json" and not named:
                    self.package_scripts(path, name, rest, depth)
                elif name in ("make", "gmake", "just"):
                    # make -n runs no recipe; its variable lines ($(shell ...)) still run.
                    dry = name != "just" and any(a in ("-n", "--dry-run", "--just-print", "--recon") for a in rest)
                    self.script(path, shell=True, targets=[None] if dry else [
                        a for j, a in enumerate(rest) if not a.startswith("-") and "=" not in a and not (
                            j and rest[j - 1] in dirs + files + ("-I", "-o", "-W"))])
                else:
                    self.script(path, shell=True)
            return
        if "/" in first:
            self.script(first)
        if GIT_NAME.match(name):
            self.git(name, rest, env, redirs, depth)

    def push(self, sub, args, target, folder, configs):
        """A push, send-pack or http-push: the commits it sends, judged as a branch update is
        (_push_targets), or a hold when they cannot be worked out here."""
        if self.from_input or self.elsewhere:
            self.actions.append(dict(target, kind="push", sub=sub, why="it runs inside %s, so part of what it is told "
                                     "to send or where it runs is not in the command" % (
                                         "git submodule foreach" if self.elsewhere else "xargs, find -exec or parallel")))
            return
        words = [self.expand(a) for a in args]
        if any(w is None for w in words):
            if self.in_file:
                # A release script's `git push origin "$tag"`: left to the pre-push hook as a push in a script is.
                self.actions.append(dict(target, kind="push", sub=sub, scripted=True, why="it names what to send "
                                         "with a variable or a substitution set outside the command"))
            else:
                self.override("git %s with an argument built by a variable or a substitution it cannot read" % sub)
            return
        if any(re.search(r"\s", w) and "$" in a for w, a in zip(words, args)):
            self.actions.append(dict(target, kind="push", sub=sub, why="an argument holds spaces after its variables "
                                     "are filled in, so how the shell splits it is not known here"))
            return
        explicit = sub != "push" or bool([w for w in words if not w.startswith("-")][1:])
        if self.push_config and not explicit:
            self.actions.append(dict(target, kind="push", sub=sub, why="an earlier step of the same command changes "
                                     "the settings that decide what it sends"))
            return
        if folder is None:
            self.actions.append(dict(target, kind="push", sub=sub, why="which repository it runs in is not known"))
            return
        out = {}
        found, why = _push_targets(folder, sub, words, configs, out)
        if found is None:
            self.actions.append(dict(target, kind="push", sub=sub, why=why))
            return
        self.actions.append(dict(target, kind="write", sub=sub, untracked=False, targets=found, strict=sub != "push",
                                 dynamic=self.dynamic, env_unknown=self.env_unknown, remote=out.get("remote"),
                                 push_words=words))

    def payloads(self, sub, args, folder, depth):
        """The command strings that rebase --exec, bisect run, submodule foreach, filter-branch
        filters and difftool --extcmd run, each read as a command of its own."""
        strings, argv, elsewhere = [], None, False
        if sub in ("rebase", "difftool"):
            long = "--exec" if sub == "rebase" else "--extcmd"
            i = 0
            while i < len(args) and args[i] != "--":
                a = args[i]
                if a == long or (a.startswith("-") and not a.startswith("--") and a.endswith("x")):
                    strings.extend(args[i + 1:i + 2])
                    i += 2
                    continue
                if a.startswith(long + "="):
                    strings.append(a.split("=", 1)[1])
                elif a.startswith("-x") and len(a) > 2:
                    strings.append(a[2:])
                i += 1
        elif sub == "bisect" and args[:1] == ["run"]:
            argv = args[1:]
        elif sub == "submodule" and "foreach" in args:
            rest = args[args.index("foreach") + 1:]
            while rest and rest[0].startswith("-"):
                rest = rest[1:]
            strings, argv, elsewhere = (rest, None, True) if len(rest) == 1 else ([], rest, True)
        elif sub == "filter-branch":
            for i, a in enumerate(args):
                opt, eq, value = a.partition("=")
                if opt in FILTER_OPTIONS:
                    strings.extend([value] if eq else args[i + 1:i + 2])
        if not strings and not argv:
            return
        start = len(self.actions)
        flags = {"elsewhere": True} if elsewhere else {}
        for text in strings:
            self.nested(folder, self.run, text, depth + 1, **flags)
        if argv:
            self.nested(folder, self.command, argv, {}, [], depth + 1, **flags)
        if elsewhere:
            # Commits in each submodule are the submodule's own hooks' to judge.
            self.actions[start:] = [a for a in self.actions[start:]
                                    if a["kind"] not in ("commit", "write", "patch") or a.get("sub") in PUSHERS]

    def real_program(self, word):
        """The real path of the program a word runs (a link followed), or None."""
        try:
            if "/" in word:
                path = os.path.join(self.folder or self.cwd, os.path.expanduser(word))
            else:
                safe = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep) if os.path.isabs(p))
                path = shutil.which(word, path=safe or "/usr/bin:/bin")
            return os.path.realpath(path) if path and os.path.lexists(path) else None
        except (OSError, ValueError):
            return None

    def env_command(self, rest, env, redirs, depth):
        env = dict(env)
        i = 0
        while i < len(rest):
            a = rest[i]
            if a in ("-S", "--split-string") or (a.startswith("-S") and len(a) > 2) or a.startswith("--split-string="):
                text = rest[i + 1] if a in ("-S", "--split-string") and i + 1 < len(rest) else a.split("=", 1)[-1] if "=" in a else a[2:]
                if "$" in text or "`" in text:
                    self.opaque()
                    return
                try:
                    words = shlex.split(text)
                except ValueError:
                    self.opaque()
                    return
                after = rest[i + 2:] if a in ("-S", "--split-string") else rest[i + 1:]
                self.command(words + after, env, redirs, depth)
                return
            if a in ("-C", "--chdir") and i + 1 < len(rest):
                target = self.expand(rest[i + 1])
                self.folder = None if target is None or self.folder is None else os.path.join(self.folder, target)
                self.moved = True
                i += 2
                continue
            if a in ("-u", "--unset") and i + 1 < len(rest):
                i += 2
                continue
            if a.startswith("-"):
                i += 1
                continue
            if ASSIGNMENT.match(a):
                name, _, value = a.partition("=")
                env[name] = self.expand(value)
                i += 1
                continue
            if ("$" in a or "`" in a) and ("=" in a or self.expand(a) is None or "=" in (self.expand(a) or "")):
                self.env_unknown = True       # env "${v}X=1" git ...: an assignment the hook cannot read
                i += 1
                continue
            self.command(rest[i:], env, redirs, depth)
            return

    def repo_alias(self, folder, name):
        if self.aliases is None:
            return _MISSING
        if folder not in self.alias_cache:
            try:
                self.alias_cache[folder] = self.aliases(folder) or {}
            except Exception:
                self.alias_cache[folder] = {}
        return self.alias_cache[folder].get(name, _MISSING)

    def git(self, name, rest, env, redirs, depth):
        env = dict(self.exported, **env)
        folder, git_dir, work_tree = self.folder, None, None
        inline, unknown_aliases, configs = {}, False, []
        skips = ("AI_HYGIENE_SKIP" in env or "AI_GATE_BYPASS" in env or any(k.startswith("GIT_CONFIG") for k in env)
                 or self.env_unknown)
        program = any(k.startswith(("GIT_CONFIG", "GIT_EXEC_PATH", "GIT_SSH", "GIT_EDITOR", "GIT_SEQUENCE_EDITOR",
                                    "GIT_PAGER", "GIT_ASKPASS", "GIT_EXTERNAL_DIFF", "GIT_TEMPLATE_DIR")) for k in env)
        if any(k.startswith(("GIT_CONFIG", "GIT_EXEC_PATH")) for k in env):
            unknown_aliases = True
        if any(v is None for k, v in env.items() if k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")):
            folder = None
        args = ([name[4:]] if name != "git" else []) + list(rest)
        sub, subargs = "", []
        for _ in range(10):
            i = 0
            while i < len(args) and args[i].startswith("-"):
                opt, eq, value = args[i].partition("=")
                if opt in GIT_VALUE_OPTIONS and not eq:
                    value = args[i + 1] if i + 1 < len(args) else ""
                    i += 2
                else:
                    i += 1
                rawvalue = value
                value = self.expand(value)
                if opt == "-C":
                    folder = None if value is None or folder is None else os.path.join(folder, os.path.expanduser(value))
                elif opt == "--git-dir":
                    git_dir = value if value is not None else ""
                    folder = folder if value is not None else None
                elif opt == "--work-tree":
                    work_tree = value
                    folder = folder if value is not None else None
                elif opt in ("-c", "--config-env"):
                    raw = rawvalue or ""
                    if value is None:
                        unknown_aliases = True
                        skips = True
                        if re.search(r"[$`]", raw.partition("=")[0]) or re.search(r"(?i)hookspath|include", raw):
                            self.override("git -c with a setting name built by a variable or a substitution")
                        continue
                    key, _, setting = value.partition("=")
                    key = key.lower()
                    configs.append((key, setting if opt == "-c" else None))
                    if ("hookspath" in key or key.startswith("include")) and re.search(r"[$`]", raw):
                        # Literal text is held by owner_only; an alias's own -c is judged like --no-verify.
                        self.override("git -c %s, which moves or adds to git's hooks or config" % _plain(key, 80))
                    if PROGRAM_KEY.match(key):
                        program = True
                    if key.startswith("alias."):
                        inline[key[len("alias."):]] = setting if opt == "-c" else None
                    if "hookspath" in key:
                        skips = True
                    if key.startswith("include"):
                        unknown_aliases = True
                elif opt == "--exec-path" and eq:
                    self.opaque(folder)
                    return
            if i >= len(args):
                return
            sub = self.expand(args[i])
            subargs = args[i + 1:]
            if sub is None:
                self.nested(folder, self.blind, args[i], True)
                return
            if sub in BUILTINS:
                break
            key = sub.lower()
            value = inline[key] if key in inline else self.repo_alias(folder or self.cwd, key)
            if value is _MISSING:
                if unknown_aliases:
                    self.opaque(folder)
                    return
                if sub not in _git_commands():
                    # git help.autocorrect may run a near command in its place (pushh: push).
                    self.nested(folder, self.unread, sub, "", "git %s is not a git command, alias or git-%s program "
                                "here, and git may run a command it resembles instead (help.autocorrect), so the "
                                "commit gate cannot tell what it does" % (_plain(sub, 40), _plain(sub, 40)))
                    return
                break                     # a command of its own (git lfs, git-foo on PATH)
            if value is None:
                sub = "commit"            # --config-env: the value cannot be known here
                break
            value = value.strip()
            if value.startswith("!"):
                saved, self.folder = self.folder, folder
                self.run(value[1:] + "".join(" " + shlex.quote(a) for a in subargs), depth + 1)
                self.folder = saved
                return
            try:
                args = shlex.split(value) + list(subargs)
            except ValueError:
                self.opaque(folder)
                return
        else:
            self.opaque(folder)           # an alias chain that does not end
            return
        target = {"folder": folder, "git_dir": git_dir, "work_tree": work_tree, "env": env, "skips": skips}
        self.reach.append(target)
        words = [(self.expand(a) or a).split("=", 1)[0] for a in subargs]
        if sub not in ("commit", "am") and any(len(w) >= 6 and "--no-verify".startswith(w) for w in words):
            # Any subcommand but a commit or am, whose content is judged here in full and which
            # still pass the reference-transaction hook: what it skips cannot be judged in advance.
            self.override("git %s --no-verify" % _plain(sub, 40))
            return
        commands = [s for k, s in configs if COMMAND_KEY.match(k)] + [env[k] for k in COMMAND_ENV if k in env]
        options = PROGRAM_OPTIONS.get(sub, ())
        shorts = "".join(o[1] for o in options if len(o) == 2)
        for j, arg in enumerate(subargs):
            following = subargs[j + 1] if j + 1 < len(subargs) else ""
            opt, eq, value = arg.partition("=")
            if opt.startswith("--"):
                if len(opt) > 2 and any(o.startswith(opt) for o in options):
                    commands.append(value if eq else following)
            elif shorts:
                # A short option may close a cluster and hold its value: -lOsh, -ush.
                short = re.match(r"-[A-Za-z0-9]*?[%s](.*)" % shorts, arg)
                if short:
                    commands.append(short.group(1) or following)
        for text in commands:
            if text is None:
                self.opaque(folder, narrow=True)
            elif text.strip():
                self.nested(folder, self.run, text.strip().lstrip("!"), depth + 1)
        self.payloads(sub, subargs, folder, depth)
        setting = _program_setting(sub, [self.expand(a) or a for a in subargs])
        if setting:
            self.nested(folder, self.unread, setting, "", "git %s sets %s, a program git runs later on its own, where "
                        "the commit gate cannot read it; which programs git runs is the owner's to set, in a terminal"
                        % (sub, _plain(setting, 80)))
        if program:
            # A setting that names a program git runs (an fsmonitor, a filter, an editor, hooks
            # elsewhere), on any git command: it runs what this hook cannot see.
            self.actions.append(dict(target, kind="write", sub="config", untracked=False))
        if _changes_index(sub, subargs):
            self.wrote = True             # the index a later commit records is not the one here now
        if sub == "worktree" and "add" in subargs:
            plain = [a for a in subargs[subargs.index("add") + 1:] if not a.startswith("-")]
            if plain:
                self.created.append(os.path.normpath(os.path.join(folder or self.cwd, os.path.expanduser(plain[0]))))
        if sub == "commit":
            options = _commit_options(subargs)
            self.actions.append(dict(target, kind="commit", options=options, adds=list(self.adds),
                                     other=list(self.other), opaque=options["from_file"] or self.adds_opaque,
                                     after_write=self.wrote))
        elif sub in ("add", "stage"):
            if any(a.startswith("--pathspec-from-file") for a in subargs):
                self.adds_opaque = True
            self.adds.append((folder, subargs))
        if sub in ("am", "apply"):
            files = [a for a in subargs if not a.startswith("-")] + [t for op, t in redirs if op == "<"]
            self.actions.append(dict(target, kind="patch", files=files))
        if sub == "config" and not any(a in ("--get", "--get-all", "--get-regexp", "--list", "-l", "--show-origin",
                                             "--show-scope", "--get-urlmatch") for a in subargs) \
                and any(PUSH_CONFIG_KEY.match(self.expand(a) or "") or self.expand(a) is None for a in subargs
                        if not a.startswith("-")):
            self.push_config = True
        keys = [a for a in subargs if not a.startswith("-")]
        keys = keys[1:2] if keys[:1] and keys[0] in ("set", "unset", "rename-section", "remove-section") else keys[:1]
        if sub == "config" and keys and self.expand(keys[0]) is None and not any(
                a in ("--get", "--get-all", "--get-regexp", "--list", "-l", "get", "list") for a in subargs):
            self.override("git config with a setting name built by a variable or a substitution")
        if sub in PUSHERS:
            self.push(sub, subargs, target, folder, configs)
        elif sub.startswith("remote-") or sub in ("receive-pack",):
            self.actions.append(dict(target, kind="push", sub=sub, why="git %s speaks a transport protocol directly, "
                                     "so what it sends cannot be read in advance" % _plain(sub, 40)))
        elif _writes(sub, subargs, folder):
            words = _targets(sub, subargs)
            if words is not None:
                words = [self.expand(w) for w in words]
                words = None if any(w is None for w in words) else words
            self.actions.append(dict(target, kind="write", sub=sub, untracked=False, targets=words,
                                     dynamic=self.dynamic, env_unknown=self.env_unknown))
        if sub in INDEX_COMMANDS:
            self.other.append((folder, sub))
        if sub not in READ_ONLY:
            self.dynamic = True


_COMMANDS = []


def _git_commands():
    """The commands git runs by name here: its own, and git-<name> programs on its exec path and
    on PATH (absolute entries only). BUILTINS alone when git does not answer."""
    if not _COMMANDS:
        safe = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep) if os.path.isabs(p))
        try:
            r = subprocess.run(["git", "--list-cmds=builtins,main,others"], capture_output=True, text=True, cwd="/",
                               timeout=_budget(HOOK_GIT_TIMEOUT), env=dict(os.environ, PATH=safe or "/usr/bin:/bin"))
            found = set(r.stdout.split()) if r.returncode == 0 else set()
        except (OSError, subprocess.SubprocessError):
            found = set()
        _COMMANDS.append(found | BUILTINS)
    return _COMMANDS[0]


def _changes_index(sub, args):
    """True for git commands that change the index or tracked files in ways a commit later in the
    same command records and this hook cannot replay in advance."""
    if sub == "stash":
        return any(a in ("pop", "apply", "branch") for a in args[:1])
    if sub == "restore":
        return any(a in ("-S", "--staged") or a.startswith(("--source", "-s")) for a in args)
    if sub == "apply":
        return any(a in ("--cached", "--index") for a in args)
    if sub == "checkout":
        return "--" in args and args.index("--") > 0 and not args[0].startswith("-")
    return sub in ("read-tree", "update-index", "mv", "checkout-index")


def analyze(command, cwd, aliases=None, reach=None):
    """(actions, moved) for a shell command: see _Reader. moved: it changes folder on the way.
    reach, a list: filled with where each git command runs, and a None for a part the hook cannot
    read (which may run git anywhere)."""
    reader = _Reader(cwd, aliases)
    reader.command_text = command
    reader.run(_without_data(command))
    if reach is not None:
        reach.extend(reader.reach + ([{"folder": None}] if reader.unreadable else []))
    named = [w for w in reader.words if w and not w.startswith("-") and "\0" not in w]
    # An unreadable command is judged on the tracked, staged and named files: an untracked notes
    # file it never names does not hold it. Text that takes untracked files (add -A, stash -u)
    # widens that to every untracked file.
    wide = bool(UNTRACKED_TEXT.search(command))
    for action in reader.actions:
        action.setdefault("named", named)
        action.setdefault("wide", wide)
        if action.get("after_write"):
            action.setdefault("text", command[:200_000])
    return reader.actions, reader.moved


def find_commits(command, cwd, aliases=None):
    """One dict per `git commit` the shell command would run that the hook can read: folder,
    options (from _commit_options), adds (the `git add` runs before it, as (folder, arguments))
    and other (git commands before it that change the index in ways the hook cannot replay). An
    alias of commit counts: one set with -c or --config-env on that git, and, when aliases is
    given, one that aliases(folder) -> {name: value} reports from the repository's config."""
    return [a for a in analyze(command, cwd, aliases)[0] if a["kind"] == "commit"]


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


# Setting values that run nothing: a boolean, or a pager that only prints.
HARMLESS_VALUE = re.compile(r"(?i)^(?:true|false|yes|no|on|off|[01]|)$|^(?:cat|less|more)(?:\s+-[A-Za-z]+)*$")
CONFIG_READS = {"--get", "--get-all", "--get-regexp", "--list", "-l", "--show-origin", "--show-scope", "--get-urlmatch",
                "--unset", "--unset-all", "--remove-section", "get", "list", "unset", "remove-section"}
# The last part of every COMMAND_KEY, for a section renamed into one.
PROGRAM_LEAVES = ("editor", "pager", "sshcommand", "askpass", "fsmonitor", "gitproxy", "external", "command",
                  "textconv", "clean", "smudge", "process", "driver", "helper", "program", "cmd", "receivepack",
                  "uploadpack")
CONFIG_VALUED = {"-f", "--file", "--blob", "--type", "--default", "--comment", "--value"}


def _program_setting(sub, args):
    """The key a git config (or git clone -c) sets to a program git runs later (core.pager,
    diff.external, a filter driver, core.fsmonitor...), else None. Such a setting is held: the
    program would run on a later git command that reads nothing, which the shell quick path lets
    through, so it is treated as the alias it is. git config --edit opens the whole file in an
    editor and counts too."""
    pairs = []
    if sub == "config":
        if any(a in ("-e", "--edit", "edit") for a in args):
            return "the config file (--edit)"
        if any(a in CONFIG_READS for a in args):
            return None
        plain = [a for j, a in enumerate(args) if not a.startswith("-") and not (j and args[j - 1] in CONFIG_VALUED)]
        if any(a in ("--rename-section", "rename-section") for a in args):
            # The keys move with the section: y.clean renamed to filter.z is filter.z.clean.
            new = plain[-1] if plain else ""
            return new if any(COMMAND_KEY.match(new + "." + leaf) for leaf in PROGRAM_LEAVES) \
                or re.match(r"(?i)^submodule\.", new) else None
        plain = plain[1:] if plain[:1] == ["set"] else plain
        if plain:
            pairs.append((plain[0], plain[1] if len(plain) > 1 else ""))
    elif sub == "clone":
        for j, a in enumerate(args):
            if a in ("-c", "--config") and j + 1 < len(args):
                pairs.append(args[j + 1].partition("=")[::2])
            elif a.startswith("--config="):
                pairs.append(a[len("--config="):].partition("=")[::2])
    for key, value in pairs:
        if (COMMAND_KEY.match(key) or re.match(r"(?i)^(?:protocol\.(?:.+\.)?allow|submodule\..+\.update)$", key)) \
                and not HARMLESS_VALUE.match(value.strip()):
            return key
    return None


def _owner_paths():
    """Real paths of what only the owner changes in the home folder (_home_owner_paths), folders
    and files together."""
    folders, files, claude = _home_owner_paths()
    return folders + files + [os.path.join(claude, "settings.json")]


def _glob_targets(word, folder):
    """The existing paths a word with a glob, ~ or a variable reaches, read the way the shell would."""
    import glob
    text = os.path.expandvars(os.path.expanduser(word))
    if not text:
        return []
    # A variable the shell fills in later (a loop variable) may stand for any name.
    text = re.sub(r"\$(?:\{[^}/]*\}|[A-Za-z_][A-Za-z0-9_]*|[@*#?$!0-9])", "*", text)
    base = text if os.path.isabs(text) else os.path.join(folder or "/", text)
    if not any(c in text for c in "*?["):
        return [base]
    try:
        # A variable may stand for a hidden folder (.git), which a plain * does not match.
        return (glob.glob(base) + glob.glob(re.sub(r"(^|/)\*", r"\1.*", base)))[:50]
    except (OSError, ValueError, re.error):
        return []


def _owner_target(word, cwd, owner, local=True):
    """True when a word of a command reaches a file only the owner changes, or a folder holding
    one (moving or deleting the folder takes the file with it). local=False: a git folder's own
    files do not count."""
    # $HOME and ~ name the same folder however they are spelled; a script often uses them.
    home = os.path.expanduser("~")
    word = re.sub(r"\$(?:\{HOME\}|HOME\b)", lambda _: home, word)
    for target in _glob_targets(word, cwd):
        try:
            real = os.path.realpath(target)
        except (OSError, ValueError):
            return True
        if owner_file(real) and (local or _git_dir_part(real) is None) \
                or any(o.startswith(real.rstrip("/") + "/") for o in owner):
            return True
    return False


def _opens_terminal(name, args, command):
    """True for open of a script a terminal runs or of a terminal app, and osascript naming a
    terminal: the command then runs in a real terminal, outside the Claude Code session."""
    if name == "open":
        for j, a in enumerate(args):
            if TERMINAL_FILE.search(a) or TERMINAL_APPS.match(os.path.basename(a.rstrip("/"))):
                return True
            if a in ("-a", "-b") and j + 1 < len(args) and TERMINAL_APPS.match(os.path.basename(args[j + 1].rstrip("/"))):
                return True
        return False
    return name == "osascript" and bool(re.search(r"(?i)terminal|iterm|\bwarp\b|ghostty|kitty|alacritty", command))


# find options whose value is a name pattern, not a path the command touches.
FIND_PATTERNS = {"-path", "-ipath", "-name", "-iname", "-wholename", "-iwholename", "-regex", "-iregex", "-lname",
                 "-ilname"}
# Programs that only search text: a hook setting named in their arguments is a search term.
SEARCHERS = {"grep", "egrep", "fgrep", "rg", "ag", "ack"}


def _hook_setting(command, parsed, strip):
    """The HOOK_SETTING match in a command, simple command by simple command: a search for the
    words (grep -rn GIT_CONFIG src) is not one, and --template counts only where git may run
    (npx create-react-app --template, gh repo create --template are not git)."""
    if not parsed:
        return HOOK_SETTING.search(strip(command))
    programs = []
    for ws, redirs in parsed:
        i = 0
        while i < len(ws) and (ASSIGNMENT.match(ws[i]) or ws[i] in KEYWORDS or os.path.basename(ws[i]) in WRAPPERS):
            i += 1
        programs.append((ws, redirs, i, os.path.basename(ws[i]) if i < len(ws) else ""))
    # Text found by a search and run by a shell or an interpreter (grep x | sh) is code, not a search.
    runs_code = any(n in SHELLS or n in RUNNERS or n in ("eval", "source", ".") or INTERPRETER.match(n)
                    for _, _, _, n in programs)
    for ws, redirs, i, name in programs:
        text = strip(" ".join(ws) + " " + " ".join(t for _, t in redirs))
        if name in SEARCHERS and i == 0 and not redirs and not runs_code:
            continue
        for m in HOOK_SETTING.finditer(text):
            if m.group(0).strip().startswith("--template") and not any(
                    GIT_NAME.match(os.path.basename(w)) or re.search(r"\bgit\b", w) for w in ws):
                continue
            return m
    return None


MESSAGE_HEREDOC = re.compile(r"(?m)^([ \t]*git[ \t]+(?:commit|tag|notes)\b[^\n|;&]*<<-?[ \t]*(['\"]?)(\w+)\2[^\n|;&]*)\n"
                             r"(?:.*\n)*?[ \t]*\3[ \t]*$")
ECHO_TO_FILE = re.compile(r"(?m)((?:^|[;&|(])[ \t]*(?:echo|printf)\b)[^;&|<>\n`$]*"
                          r"(>>?[ \t]*(?!(?:[\w.-]+/)*(?:config|hooks|info)\b)\w[\w.-]*(?:/\w[\w.-]*)*[ \t]*(?:$|[;&|)]))")


def _without_data(command, echo=False):
    """The command without a git commit, tag or notes message given as a here-document and (echo)
    without the words echo or printf only write into a plain file of the project (a relative path
    with no hidden part): they are text, not settings or git commands."""
    command = MESSAGE_HEREDOC.sub(lambda m: m.group(1) + "\n" + m.group(3), command)
    return ECHO_TO_FILE.sub(r"\1 \2", command) if echo else command


def owner_only(command, cwd=None, local=True):
    """The hold-back message for a command that takes a decision only the owner makes, else None:
    accepting findings, the ledger, harness trust, harness team, harness-exclude, harness.off, AI_GATE_BYPASS,
    AI_RULES_HOME, gate-excluded with arguments, any setting that moves git's hooks
    (core.hooksPath, --template, init.templateDir), a write of any kind (a redirection, cp, mv,
    find -delete or -exec, an interpreter...) that names or reaches the owner's setup
    (_home_owner_paths) or a git folder's config, hooks and gate records, also through a link the
    same command makes, a program that fakes a terminal (script, expect...) or opens a real one
    (open of a .command file or a terminal app, osascript naming a terminal), or harness run
    through a variable or a glob. local=False (every repository the command works in is excluded):
    only what reaches beyond that repository counts (OWNER_GLOBAL, the owner's setup, a hooks
    setting for --global or --system, a write that reaches the home owner paths)."""
    if READ_HOOK_SETTING.match(command):
        return None
    command = ECHO_WORD.sub(r"\1", _without_data(command, echo=True))
    parsed = _parse(command) or []
    # A link the command makes (ln -s .git g; ... > g/hooks/pre-push) is read as its source in
    # the words after it, so the write is judged where it lands.
    links = {}
    for ws, _ in parsed:
        plain = [w for w in ws if not w.startswith("-")]
        if plain[:1] == ["ln"] and len(plain) >= 3:
            links[plain[-1].rstrip("/")] = plain[-2].rstrip("/")
    if links:
        swap = lambda w: next((src + w[len(link):] for link, src in links.items()
                               if w == link or w.startswith(link + "/")), w)
        parsed = [([swap(w) for w in ws], [(op, swap(t)) for op, t in redirs]) for ws, redirs in parsed]
        command = " ".join(shlex.quote(w) for ws, redirs in parsed for w in ws + [t for _, t in redirs]) + "\n" + command
    words = " ".join(w for ws, _ in parsed for w in ws)
    strip = lambda text: re.sub(r"\bcommit\b[^;&|\n]*?\s--template(?:=|\s+)\S+", "", text)
    owner_re, text_re = (OWNER_ONLY, OWNER_TEXT) if local else (OWNER_ONLY_GLOBAL, OWNER_TEXT_GLOBAL)
    hit = owner_re.search(command) or owner_re.search(words) or GATE_EXCLUDED_ARGS.search(command)
    if not hit:
        hit = _hook_setting(command, parsed, strip)
        if hit and not local and not re.search(r"--(?:global|system)\b|(?<![\w-])(?:export|declare|typeset|env)\b", command):
            hit = None                    # a setting for this one excluded repository or command
    if not hit and local:
        hit = PUSH_SKIP.search(command) or PUSH_SKIP.search(words)
    if not hit:
        programs = []
        for ws, redirs in parsed:
            ws = [w for w in ws if not ASSIGNMENT.match(w)]
            i = 0
            while i < len(ws) and (ws[i] in KEYWORDS or os.path.basename(ws[i]) in WRAPPERS or ws[i].startswith("-")):
                i += 1
            if i < len(ws):
                programs.append((os.path.basename(ws[i]), ws[i], ws[i + 1:]))
        for name, word, args in programs:
            if name in PTY_PROGRAMS or _opens_terminal(name, args, command):
                hit = word
            elif "harness" in word and any(re.search(r"[$`*?\[]", a) for a in args):
                hit = word
            elif re.search(r"[$`*?\[]", word) and re.search(r"harness|gate-ex|ai-rules", command):
                hit = word                # h=harness; $h trust, or ~/.ai-rules/bin/gate-exclu* --record
            if hit:
                break
    if not hit and WRITE_WORD.search(command):
        # Variables the command itself sets (d=.git; rm $d/hooks/pre-push) are filled in first.
        assigned = {}
        for ws, _ in parsed:
            for w in ws:
                if ASSIGNMENT.match(w) and not re.search(r"[$`]", w):
                    name, _, value = w.partition("=")
                    assigned[name] = value
        filled = VARIABLE.sub(lambda m: assigned.get(m.group(1) or m.group(2), m.group(0)), command)
        hit = text_re.search(command) or text_re.search(filled) or (local and GIT_FOLDER_TAIL.search(command))
        if not hit:
            owner = _owner_paths()
            checked = 0
            for ws, redirs in parsed:
                for j, word in enumerate(list(ws) + [t for _, t in redirs]):
                    if len(word) > 4096 or j and j < len(ws) and ws[j - 1] in FIND_PATTERNS:
                        continue          # find -path './.git/*': a pattern to match, not a file
                    if not re.search(r"[/~*?\[$]", word):
                        # A plain name in the folder: only a second hard link can make it the owner's.
                        try:
                            if not cwd or os.lstat(os.path.join(cwd, word)).st_nlink < 2:
                                continue
                        except (OSError, ValueError):
                            continue
                    checked += 1
                    if checked > 200 or _owner_target(word, cwd, owner, local):
                        hit = word
                        break
                if hit:
                    break
    if not hit:
        return None
    what = hit.group(0) if hasattr(hit, "group") else hit
    return ("Held back: \"%s\" in this command is the owner's decision. The commit gate holds commands that accept "
            "review findings, change the review ledger, move or skip git's hooks (core.hooksPath, a config include, "
            "GIT_CONFIG_*, AI_RULES_HOME, --template, init.templateDir, git push --no-verify), write to the owner's "
            "setup (~/.ai-rules, Claude Code's settings and hooks, ~/.git-templates, the global git config) or to a "
            "git folder's config, hooks or gate records, fake or open a terminal, or change which repositories the "
            "commit gate trusts or leaves out (harness review --accept, harness trust, harness team, harness-exclude, harness.off, "
            "gate-excluded, AI_GATE_BYPASS). Ask the owner to run it themselves in a terminal. To lift a block "
            "yourself, fix the finding and review again with /precommit." % _plain(what.strip(), 80))


# --- the Claude Code hook: checking what a command commits -----------------------------------

def _held(top, messages):
    return "Commit held back in %s by the pre-commit gate.\n%s%s" % (top, "\n".join(messages), _pending_note(top))


def _pending_note(top):
    """A line for a repository that an unconfirmed harness-exclude line would leave out: such a
    line does not count for the gate until the owner confirms it (gate_confirmations)."""
    try:
        pending = [l.strip() for l in unconfirmed("harness-exclude")]
        if not pending:
            return ""
        patterns = [str(project.canonical(os.path.expanduser(l))) for l in pending if not any(c in l for c in "*?[")]
        if project.is_excluded(Path(top), patterns, skip_file=False):
            return ("\nA harness-exclude line for this repository has not been confirmed by the owner, so the gate does "
                    "not honour it yet: it counts once the owner runs harness confirm in a terminal.")
    except Exception:
        pass
    return ""


def _commit_notes(top, fp, current, result):
    state, info = result["state"], result["info"]
    if state == "ok":
        return list(result["notes"])
    lines = ["Review gate note for %s: %s (fingerprint %s)." % (top, NOT_RUN, fp[:12])]
    if state == "malformed":
        lines.append("The stamp %s is malformed: %s." % (stamp_path(top, fp).relative_to(top), _plain("; ".join(info), 400)))
    elif state == "stale":
        lines.append("The last review was for other changes.")
    if fp != current:
        lines.append("This commit takes changes that are not staged yet (git add in the same command, -a, "
                     "or paths), so a review of the staged changes would not cover them.")
    lines.append("Run /precommit to review the staged changes and write the stamp.")
    return ["\n".join(lines)] + list(result["notes"])


def _gaps_message(top, gaps):
    return ("the gate could not check everything this command may commit in %s (%s)" % (top, "; ".join(gaps)))


def check_commit(commit):
    """(block, message) for a find_commits entry, or None when there is nothing to say.

    A commit is held back when what it records would be blocked: an open critical or high
    finding in the stamp for exactly those changes or in the review ledger on a file or content
    it records, a secret, or a conflict marker. A missing, stale or malformed stamp is a note. A
    commit that skips the git hook (--no-verify, core.hooksPath, AI_HYGIENE_SKIP) and cannot be
    checked in full is held back; one the git hook will see is let through with a note."""
    folder, options = commit["folder"], commit["options"]
    if options["dry_run"]:
        return None
    skips = options.get("no_verify") or commit.get("skips")
    top, failed = _top(folder)
    if top is None:
        if failed and skips:
            return True, _held(folder, [_gaps_message(folder, ["git did not answer whether this is a repository"])])
        return None
    mode = gate_mode(top)
    if mode == "off":
        return None
    if mode == "on":
        prune(top)
    if commit.get("after_write") and skips:
        # Files written earlier in the same command are not on disk yet: what the command itself
        # says is read for secrets, and the commit is checked as one the hook cannot read.
        found = text_check(commit.get("text") or "")
        later = ("no git hook here checks it later either, since core.hooksPath names hooks that do not run the gate"
                 if commit.get("hooks_gap") else "the reference-transaction hook checks it as the branch moves")
        return True, _held(top, found + [
            "this command changes files or the index and then commits without the git pre-commit hook, so what it "
            "commits cannot be checked in advance (%s). Run the edit first, then commit in a command of its own."
            % later])
    current = fingerprint(top)
    same = [x for f, x in commit.get("other", []) if toplevel(f) == top]
    adds = [(f, args) for f, args in commit.get("adds", []) if toplevel(f) == top]
    if same or commit.get("opaque"):
        result = gate_check(top, None, current, mode, worktree=_scope(commit), named=commit.get("named") or ())
        if result["held"]:
            return True, _held(top, result["held"])
        if result["gaps"] and skips:
            return True, _held(top, [_gaps_message(top, result["gaps"])])
        if mode == "quiet":
            return None
        what = ("runs git %s before git commit" % ", git ".join(sorted(set(same)))) if same else \
            "stages files the gate cannot list (--pathspec-from-file)"
        return False, ("Review gate note for %s: this command %s, so the gate cannot check the result in advance. "
                       "Run that on its own first, then /precommit." % (top, what))
    if options.get("all") or options.get("paths") or adds:
        out = []

        def judge(index):
            if index is None:
                out.append(None)
            else:
                replayed = fingerprint(top, index=index)
                out.append((replayed, gate_check(top, index, replayed, mode)))
        _with_commit_index(top, folder, options, adds, judge)
        if out[0] is None:
            log({"event": "no-fingerprint", "folder": str(folder)})
            result = gate_check(top, None, current, mode, worktree=_scope(commit), named=commit.get("named") or ())
            if result["held"]:
                return True, _held(top, result["held"])
            why = WHY[0] if WHY else "git could not build the index"
            if skips:
                return True, _held(top, [_gaps_message(top, [why + ", so what this commit records is unknown"])])
            if mode == "quiet":
                return None
            return False, ("Review gate note for %s: the gate could not work out in advance what this commit records: "
                           "%s. The git pre-commit hook checks it when it runs. To have it reviewed first, stage the "
                           "changes on their own, then /precommit." % (top, why))
        fp, result = out[0]
    else:
        fp = current
        if fp == EMPTY:
            return None
        result = gate_check(top, None, fp, mode)
    if result["held"] and commit.get("after_write") and not skips:
        # An earlier step of the same command writes files (echo merged > README after a conflict):
        # what was read here is their old content. The git pre-commit hook sees the new content.
        if mode == "quiet":
            return None
        return False, ("Review gate note for %s: this command writes files before it commits, so the gate read their "
                       "old content, which it would block:\n%s\nThe git pre-commit hook checks what the commit really "
                       "records." % (top, "\n".join(result["held"])))
    if result["held"]:
        return True, _held(top, result["held"])
    if result["gaps"]:
        if skips:
            return True, _held(top, [_gaps_message(top, result["gaps"])])
        result["notes"].append(_gaps_message(top, result["gaps"]) + "; the git hook checks it when it runs")
    if fp == EMPTY or mode == "quiet":
        return None
    if fp is None:
        return (False, "\n".join(result["notes"])) if result["notes"] else None
    notes = _commit_notes(top, fp, current, result)
    return (False, "\n".join(notes)) if notes else None


def _scope(action):
    """How much of the working tree an unreadable command may take: "all" (untracked files too)
    when it says so (add -A, stash -u) or cannot be read at all, else "named" (tracked files and
    the files it names)."""
    return "all" if action.get("wide", True) else "named"


def _top(folder):
    """(top, failed): the repository holding folder, or None; failed when git did not answer (too
    slow, or missing), which is not the same as "not a repository"."""
    if not os.path.isdir(str(folder)):
        return None, False
    r = _git(folder, "rev-parse", "--show-toplevel")
    if r is None:
        return None, True
    if r.returncode != 0 or not r.stdout.strip():
        return None, False
    return Path(r.stdout.strip()), False


def _resolve(action, cwd):
    """(folder, index, unknown) for an action: the folder git would work in, the index file it
    would use (None for the usual one), and whether the hook had to guess."""
    env = action.get("env") or {}
    folder = action.get("folder")
    unknown = folder is None
    folder = folder or cwd
    work = action.get("work_tree") or env.get("GIT_WORK_TREE")
    git_dir = action.get("git_dir")
    git_dir = git_dir if git_dir is not None else env.get("GIT_DIR")
    if git_dir == "" or any(k in env and env[k] is None for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")):
        unknown = True
    if work and (git_dir or toplevel(folder) is None):
        # With no git folder named, git finds it from where it runs, and the commit lands there.
        folder = os.path.join(folder, os.path.expanduser(work))
    elif git_dir:
        path = os.path.join(folder, os.path.expanduser(git_dir))
        if os.path.basename(path.rstrip("/")) == ".git":
            folder = os.path.dirname(path.rstrip("/"))
        else:
            r = _git(folder, "--git-dir", path, "rev-parse", "--show-toplevel")
            folder = r.stdout.strip() if r is not None and r.returncode == 0 and r.stdout.strip() else folder
            unknown = unknown or r is None or r.returncode != 0
    index = env.get("GIT_INDEX_FILE")
    if "GIT_INDEX_FILE" in env and index is None:
        unknown = True
    if index:
        index = os.path.join(folder, os.path.expanduser(index))
        if not os.path.isfile(index):
            index = None
    return folder, index, unknown


def run_checks(actions, cwd, moved=False):
    """(held, notes): the messages for what the actions of one shell command may commit."""
    held, notes = [], []
    plans = {}                            # top -> {"worktree": level, "indexes": set(), "skips": bool}
    rank = {None: 0, "tracked": 1, "named": 2, "all": 3}
    cwd_top, committed = [], set()

    def at_cwd():
        if not cwd_top:
            cwd_top.append(toplevel(cwd))
        return cwd_top[0]

    def plan(top, level, skips, index=None, named=()):
        p = plans.setdefault(top, {"worktree": None, "indexes": set(), "skips": False, "named": []})
        p["named"].extend(n for n in named or () if n not in p["named"])
        if rank[level] > rank[p["worktree"]]:
            p["worktree"] = level
        p["skips"] = p["skips"] or skips
        if index:
            p["indexes"].add(index)

    unknown_repo, hooks_gap = [], {}
    for action in actions:
        if _DEADLINE and time.monotonic() > _DEADLINE[0]:
            raise OutOfTime()
        kind = action["kind"]
        may_skip = kind != "commit" or action["options"].get("no_verify") or action.get("skips")
        if action.get("folder") is None and may_skip and kind != "patch":
            # cd to a variable, a command substitution, a CDPATH name or a folder that is not there:
            # which repository this works in is unknown, and the cwd repository is no stand-in.
            unknown_repo.append(action)
            continue
        folder, index, unknown = _resolve(action, cwd)
        top, failed = _top(folder)
        if top is None and failed and may_skip:
            held.append(_held(folder, [_gaps_message(folder, ["git did not answer whether this is a repository"])]))
            continue
        if top is not None and top not in hooks_gap:
            hooks_gap[top], note = _unexpected_hooks_path(top)
            if hooks_gap[top] and gate_mode(top) != "off" and _first_hooks_path_note(top):
                notes.append("Review gate note for %s: %s, so git checks nothing here and this hook judges each commit "
                             "and push itself, holding only what the gate would block. %s" % (top, note[0], note[1]))
        if _excluded(action, cwd, top):
            continue                      # an excluded repository is left alone
        gap = hooks_gap.get(top) if top is not None else None
        if gap and (gap is True or ("pre-commit" if kind == "commit" else "reference-transaction") in gap):
            # The git hook that would check this does not run here: the command is judged as one
            # that skips it. A push is judged against the remote when no branch update was judged.
            action = dict(action, skips=True, hooks_gap=gap is True or "reference-transaction" in gap)
            may_skip = True
        elif gap and action.get("sub") in PUSHERS and "pre-push" in gap:
            action = dict(action, skips=True)
            may_skip = True
        if top is None:
            # Not a repository yet (`git worktree add ../wt && cd ../wt`), or a folder the hook
            # could not work out: the files it can take come from here.
            top, unknown = at_cwd(), True
        if top is None:
            continue
        if kind == "commit" and not unknown and index is None:
            committed.add(top)
            commit = dict(action, folder=folder)
            try:
                result = check_commit(commit)
            except OutOfTime:
                raise
            except Exception:
                log({"event": "error", "error": traceback.format_exc()})
                result = _failed(top, commit["options"].get("no_verify") or action.get("skips"))
            if result:
                (held if result[0] else notes).append(result[1])
            continue
        if kind == "patch":
            found = patch_check(action.get("files") or [], folder)
            if found:
                held.append(_held(top, [m for _, m in found]))
            continue
        if kind == "unread":
            held.append("Held back in %s: %s, so it cannot judge it in advance. Write the git command in plain words "
                        "with no variable, substitution, xargs or inner shell around it; if the command is intended, "
                        "the owner can run it in a terminal (with AI_GATE_BYPASS=1 if a git hook objects)."
                        % (top, action["why"]))
            continue
        if kind == "push" and action.get("scripted") and top is not None and gap is not True \
                and "pre-push" not in (gap or ()):
            continue                      # the pre-push hook judges what a script pushes
        if kind == "push":
            held.append("Held back in %s: git %s uploads commits, and the commit gate cannot tell in advance which: "
                        "%s. Name what to send in plain words (git push origin <branch>), with no variable or "
                        "substitution in the command, and use git push rather than send-pack or http-push."
                        % (top, action.get("sub"), action.get("why")))
            continue
        pusher = action.get("sub") in PUSHERS
        if kind == "write" and action.get("targets") is not None and not unknown \
                and (pusher or not action.get("dynamic")):
            # A push is judged on what its words name now even after an earlier step of the same
            # command: the commits that step makes are judged below, through the index.
            if pusher and action.get("hooks_gap"):
                verdict = _judge_gap_push(top, action)
            else:
                verdict = _judge_targets(top, action["targets"])
            if verdict is None and action.get("strict"):
                verdict = ([], ["a ref it sends names no commit git knows"])
            if verdict is not None:
                lines, gaps = verdict
                if lines or (gaps and (action.get("skips") or action.get("env_unknown") or action.get("strict"))):
                    held.append("Held back in %s: git %s would put commits on a branch whose new content the commit "
                                "gate %s:\n%s\nFix what is listed in a new commit; content from another repository "
                                "that only looks like a secret (a test fixture) is the owner's call."
                                % (top, action.get("sub"), "would block" if lines else "could not check",
                                   "\n".join(lines or [_gaps_message(top, gaps)])))
                    continue
                if not action.get("dynamic"):
                    continue
        if kind == "write" and action.get("env_unknown"):
            held.append("Held back in %s: this command sets environment variables through a variable or a command "
                        "substitution (export $(...), env \"${v}=1\") and then runs git %s, which may then skip the git "
                        "hooks, and the gate cannot judge in advance what it puts on a branch. Set variables with "
                        "plain names and values, or run the git command on its own." % (top, action.get("sub")))
            continue
        level = _scope(action) if (kind == "opaque" or unknown or action.get("opaque") or action.get("dynamic")) \
            else "tracked"
        if kind == "commit":
            level = _scope(action) if unknown else None
        plan(top, level, True, index, action.get("named"))
    if unknown_repo:
        held.append("Held back: this command changes to a folder the hook cannot work out (a variable, a command "
                    "substitution, CDPATH, or a folder that is not there yet) and then runs git in a way that may "
                    "commit without the git pre-commit hook, so the commit gate cannot tell which repository to check. "
                    "cd to the repository by its path first, then run the git commands directly.")
    if moved and at_cwd() is not None and at_cwd() not in committed:
        # A cd inside a subshell ends with it; the commands after it run here again.
        plan(at_cwd(), None, True)
    for top, p in plans.items():
        try:
            mode = gate_mode(top)
            if mode == "off":
                continue
            checks = [(None, p["worktree"])] + [(index, None) for index in sorted(p["indexes"])]
            for index, level in checks:
                result = gate_check(top, index, fingerprint(top, index=index), mode, worktree=level, named=p["named"])
                if result["held"] or result["gaps"]:
                    lines = list(result["held"]) + ([_gaps_message(top, result["gaps"])] if result["gaps"] else [])
                    held.append("Held back in %s: this command may write a commit without the git pre-commit hook "
                                "seeing it, or in a way this hook cannot read in advance, and the commit gate %s:\n%s"
                                % (top, "would block it" if result["held"] else "could not check it", "\n".join(lines))
                                + "\nRun the git commands directly (plain git add and git commit), after fixing what "
                                  "is listed.")
                    break
        except OutOfTime:
            raise
        except Exception:
            log({"event": "error", "error": traceback.format_exc()})
            held.append(_failed(top, True)[1])
    return held, notes


def _first_hooks_path_note(top):
    """True the first time a repository whose hooks path skips the gate is met (kept in the logs folder)."""
    path = SHARED / "logs" / "hooks-path-noted"
    try:
        seen = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        if str(top) in seen:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join((seen + [str(top)])[-500:]) + "\n", encoding="utf-8")
    except OSError:
        pass
    return True


def _judge_targets(top, words):
    """(held lines, gaps) for the commits words name, judged as the reference-transaction hook
    judges a branch update (bin/commit-gate judge_commits: their content new to every branch and
    tag); None when a word names no commit git knows yet (made later in the same command), so the
    caller judges the index instead."""
    gate = _commit_gate()
    if gate is None or not hasattr(gate, "judge_commits"):
        return [], ["the secret and conflict scan (bin/commit-gate) is not installed"]
    shas = []
    for word in words:
        if not word or word.startswith("-") or "\0" in word:
            return None
        r = _git(top, "rev-parse", "-q", "--verify", word + "^{commit}")
        if r is None:
            return [], ["git did not answer in time"]
        if r.returncode != 0 or not HEX.match(r.stdout.strip()):
            return None
        shas.append(r.stdout.strip())
    if not shas:
        return [], []
    try:
        found = gate.judge_commits(str(top), shas, _levels(top, gate),
                                   deadline=time.monotonic() + _budget(CONTENT_BUDGET))
    except OutOfTime:
        raise
    except Exception as exc:
        return [], ["the commits it brings could not be read (%s)" % _plain(exc or "the deadline passed")]
    return ["%s  %s%s  %s" % (rule, _plain(path), ":%d:%d" % (line, col) if line else "", _plain(message, 400))
            for level, path, line, col, rule, message in found if level == "HARD"], []


def _judge_gap_push(top, action):
    """(held lines, gaps) for a push from a repository whose hooks path skips the gate, where no
    reference-transaction hook judged the commits already on its branches: everything it sends
    that the push remote's tracking refs and the judged commits do not hold is judged, as the
    pre-push hook judges a push. None when a word names no commit git knows."""
    gate = _commit_gate()
    if gate is None or not hasattr(gate, "judge_commits") or not hasattr(gate, "_existing"):
        return [], ["the secret and conflict scan (bin/commit-gate) is not installed"]
    words = list(action["targets"])
    flags = set(w.split("=", 1)[0] for w in action.get("push_words") or () if w.startswith("-"))
    for flag, prefix in (("--all", "refs/heads/"), ("--branches", "refs/heads/"), ("--mirror", "refs/"),
                         ("--tags", "refs/tags/")):
        if flag in flags:
            found = _refs(top, prefix)
            if found is None:
                return [], ["git did not list the refs it sends"]
            words.extend(found)
    shas = []
    for word in dict.fromkeys(words):
        if not word or word.startswith("-") or "\0" in word:
            return None
        r = _git(top, "rev-parse", "-q", "--verify", word + "^{commit}")
        if r is None:
            return [], ["git did not answer in time"]
        if r.returncode != 0 or not HEX.match(r.stdout.strip()):
            return None
        shas.append(r.stdout.strip())
    if not shas:
        return [], []
    remote = action.get("remote") or ""
    tracking = []
    if action.get("sub") == "push" and re.match(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$", remote) and ".." not in remote:
        r = _git(top, "for-each-ref", "--format=%(objectname)", "refs/remotes/%s/" % remote)
        tracking = r.stdout.split() if r is not None and r.returncode == 0 else []
    try:
        # Judged commits only stop the walk; a tip is never skipped because a cache names it.
        known = gate._read_scanned(gate._judged_path(str(top)))
        negatives = gate._existing(str(top), tracking + known, "commit")
        found = gate.judge_commits(str(top), shas, _levels(top, gate), deadline=time.monotonic() + _budget(CONTENT_BUDGET),
                                   negatives=negatives, tree_commits=negatives)
    except OutOfTime:
        raise
    except Exception as exc:
        return [], ["the commits it sends could not be read (%s)" % _plain(exc or "the deadline passed")]
    lines = ["%s  %s%s  %s" % (rule, _plain(path), ":%d:%d" % (line, col) if line else "", _plain(message, 400))
             for level, path, line, col, rule, message in found if level == "HARD"]
    return lines, []


def _failed(top, skips):
    if skips:
        return True, ("Held back in %s: the commit gate failed while checking this command (logged in %s), and the "
                      "command may commit without the git hook. Run the git commands directly, one at a time."
                      % (top, SHARED / "logs" / "pre-commit-review.log"))
    return False, ("Review gate note for %s: the gate failed while checking this commit (logged); the git hook "
                   "still checks it." % top)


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


HOOK_DEADLINE = 20


class _HookClock:
    """One deadline for every check of one Claude Code hook run (the hook itself may take 30 s,
    and Claude Code lets a command run when a hook times out). Past it, OutOfTime, raised between
    steps and, through a timer, in the middle of one."""

    def __init__(self, seconds):
        self.seconds = seconds
        self.armed = False

    def __enter__(self):
        _DEADLINE[:] = [time.monotonic() + self.seconds]
        if threading.current_thread() is threading.main_thread():
            import signal

            def fire(signum, frame):
                raise OutOfTime()
            try:
                self.old = signal.signal(signal.SIGALRM, fire)
                signal.setitimer(signal.ITIMER_REAL, self.seconds + 0.5)
                self.armed = True
            except (ValueError, OSError):
                pass
        return self

    def __exit__(self, *exc):
        _DEADLINE[:] = []
        if self.armed:
            import signal
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, self.old)
        return False


def hook(stdin, default_cwd=None):
    """PreToolUse on Bash. 2 with the reason on stderr holds the command back; 0 lets it run, with
    any warning as a systemMessage on stdout.

    The command is read for anything that may write a commit: git commit, an alias of it, other
    git commands that write commits or move branches without the pre-commit hook (merge,
    cherry-pick, commit-tree, update-ref, rebase, worktree add...), and anything that may run
    git where the hook cannot read it (eval, sh -c "$x", a pipe into a shell, a variable as the
    program, xargs, inline code). For those the whole gate runs on every repository the command
    may reach, and the command is held back only when the gate would block. Nothing else costs
    more than reading the command. A command whose every git command works in excluded
    repositories is let through, unless it touches the owner's setup. Errors of its own, and
    running out of time, hold the command back (the hook entry also blocks on failure)."""
    try:
        payload = json.load(stdin)
        if not isinstance(payload, dict) or payload.get("tool_name") not in (None, "Bash", "PowerShell", "Monitor"):
            return 0
        command = (payload.get("tool_input") or {}).get("command")
        if not isinstance(command, str):
            return 0
        cwd = payload.get("cwd")
        cwd = cwd if isinstance(cwd, str) and cwd.startswith("/") else default_cwd or os.getcwd()
        session = payload.get("session_id") if isinstance(payload.get("session_id"), str) else ""
        with _HookClock(HOOK_DEADLINE):
            reach = []
            actions, moved = analyze(command, cwd, repo_aliases, reach)
            excluded = bool(reach) and all(_excluded(a, cwd) for a in reach + actions)
            refused = owner_only(command, cwd, local=not excluded) or _source_commit(actions, cwd)
            if refused:
                sys.stderr.write(refused + "\n")
                return 2
            if excluded:
                return 0
            overrides = [a["why"] for a in actions if a["kind"] == "override"]
            if overrides:
                sys.stderr.write("Held back: %s. With the variables filled in, this may skip or move git's hooks "
                                 "(--no-verify, core.hooksPath, a config include, AI_GATE_BYPASS), and words the hook "
                                 "cannot read count as such a skip on git push and on -c. Write the git command in plain "
                                 "words; skipping the hooks is the owner's decision, in a terminal.\n"
                                 % _plain("; ".join(dict.fromkeys(overrides)), 400))
                return 2
            may_run_git = bool(actions) or bool(MAY_RUN_GIT.search(command))
            if may_run_git and DYNAMIC_ENV.search(command):
                sys.stderr.write("Held back: this command sets environment variables whose names or values come from a "
                                 "substitution (export $(...), export ${v}..., env \"$v=1\", X=$(...)) and then runs git or "
                                 "a program the hook cannot read. Set variables with plain names and values, or ask the "
                                 "owner to run it in a terminal.\n")
                return 2
            if may_run_git and CONFIG_HOME.search(command):
                sys.stderr.write("Held back: this command sets HOME or XDG_CONFIG_HOME for git or a program that may run "
                                 "git, which picks another global git config and so another hooks path. Run it without "
                                 "that setting, or ask the owner to run it in a terminal.\n")
                return 2
            marker = _allow_note(command)
            held, notes = run_checks(actions, cwd, moved) if actions else ([], [])
        if held:
            sys.stderr.write("\n\n".join(held) + "\n")
            return 2
        notes = _once_per_session(notes + ([marker] if marker else []), session)
        if notes:
            print(json.dumps({"systemMessage": "\n\n".join(notes)}))
        return 0
    except OutOfTime:
        log({"event": "deadline", "command": command[:200]})
        sys.stderr.write("Held back: the commit gate ran out of time (%d s) reading or checking this command. Run the "
                         "git commands directly, one at a time; the git hooks check them.\n" % HOOK_DEADLINE)
        return 2
    except Exception:
        log({"event": "error", "error": traceback.format_exc()})
        sys.stderr.write("Held back: the commit gate failed while reading this command (logged in %s). Run the git "
                         "commands directly, one at a time, or ask the owner to run it in a terminal.\n"
                         % (SHARED / "logs" / "pre-commit-review.log"))
        return 2


def _excluded(action, cwd, top=_MISSING):
    """True when an action (or a git command, from _Reader.reach) works in a repository listed in
    harness-exclude: a known folder, with no --git-dir, --work-tree or GIT_DIR pointing elsewhere
    (the commit lands in the repository of the git folder, which may be another). top: the
    repository holding the action's folder, when already known."""
    env = action.get("env") or {}
    if action.get("folder") is None or action.get("git_dir") is not None or action.get("work_tree") is not None \
            or any(k in env for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE")):
        return False
    top = _top(action["folder"])[0] if top is _MISSING else top
    return top is not None and gate_mode(top) == "off"


def _source_commit(actions, cwd):
    """The hold-back message for a command that may commit in the ai-dotfiles checkout the engine
    was installed from: SessionStart installs that checkout's own commits (doctor.update_allowed),
    so a commit there changes the owner's hooks at the next session."""
    from . import doctor
    src = doctor.source_repo()
    if src is None:
        return None
    for action in actions:
        if action["kind"] in ("commit", "patch", "opaque", "unread") or \
                action["kind"] == "write" and action.get("sub") not in PUSHERS | {"fetch"}:
            top, _ = _top(action.get("folder") or cwd)
            if top is not None and os.path.realpath(str(top)) == os.path.realpath(str(src)):
                return ("Held back: this command may commit in %s, the ai-dotfiles checkout the gate was installed "
                        "from. Its code becomes the gate when the owner next runs ./install.sh, so commits there are "
                        "the owner's to make, in a terminal; work in a worktree instead." % _plain(src, 160))
    return None


def _once_per_session(notes, session):
    """The notes without a routine "review not run" note already given for the same repository in
    this session (kept in the logs folder)."""
    routine = re.compile(r"^Review gate note for (.+?): " + re.escape(NOT_RUN) + r" \(fingerprint \w+\)\.\n"
                         r"Run /precommit[^\n]*$")
    found = [(n, routine.match(n)) for n in notes]
    if not session or not any(m for _, m in found):
        return notes
    path = SHARED / "logs" / "review-not-run-noted"
    try:
        seen = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    except OSError:
        seen = []
    keep, new = [], []
    for note, m in found:
        key = m and session + "\t" + m.group(1)
        if key and key in seen + new:
            continue
        if key:
            new.append(key)
        keep.append(note)
    if new:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join((seen + new)[-500:]) + "\n", encoding="utf-8")
        except OSError:
            pass
    return keep


HOOKS_PATH_NOTE = ("core.hooksPath (from the repository, global or included git config) names hooks that do not run "
                   "the commit gate", "To have git check too, call ~/.git-templates/hooks/pre-commit, "
                   "reference-transaction and pre-push from the hook manager's hooks.")


def _unexpected_hooks_path(top):
    """(gap, note): gap is the set of the gate's hooks (pre-commit, reference-transaction, pre-push)
    that the hooks git runs in top leave out, False when none, True when git does not answer.
    With core.hooksPath set (includes and global config counted), those its hooks do not run;
    without, those missing from the repository's own hooks folder or not this release's (deleted,
    emptied or edited by any means, which no reading of a command can rule out). note: what the
    first-time note says about it."""
    # Not hardened: the hardening sets core.hooksPath itself and would hide the value asked about.
    r = gitsafe.run(top, "config", "--get", "core.hooksPath", harden=False, timeout=_budget(HOOK_GIT_TIMEOUT))
    if r is None or r.returncode not in (0, 1):
        return True, HOOKS_PATH_NOTE
    from . import doctor
    if r.returncode == 0 and r.stdout.strip():
        found = doctor.gate_hooks_missing(top)
        return (set(found[0]) if found else False), HOOKS_PATH_NOTE
    r = gitsafe.run(top, "rev-parse", "--path-format=absolute", "--git-common-dir", timeout=_budget(HOOK_GIT_TIMEOUT))
    if r is None or r.returncode != 0 or not r.stdout.strip():
        return True, HOOKS_PATH_NOTE
    folder, want = Path(r.stdout.strip()) / "hooks", doctor.release_hooks()
    missing = set()
    def ours(path, name):
        data = safefs.read_small(os.path.realpath(path) if os.path.islink(path) else path, 1_000_000)
        return data is not None and os.access(path, os.X_OK) and (data == want[name] if want else doctor._our_hook(data))

    for name in doctor.GATE_HOOKS:
        # A hook manager that keeps the engine's hook as <name>.legacy runs it (doctor accepts it too).
        if not ours(folder / name, name) and not ours(folder / (name + ".legacy"), name):
            missing.add(name)
    return missing or False, (
        "the engine's git hooks %s are missing from %s or are not this release's" % (", ".join(sorted(missing)), folder),
        "To restore them, run %s." % doctor.update_hooks_command(top))


ALLOW_TEXT = "hygiene:allow-secret"


def _allow_note(command):
    """A note when a command writes the allow-secret marker: the owner should know where it went."""
    if ALLOW_TEXT not in command:
        return ""
    targets = re.findall(r">>?\|?\s*([^\s;&|<>]+)", command)
    try:
        words = shlex.split(command, posix=True)
    except ValueError:
        words = []
    for i, w in enumerate(words):
        if w in ("tee", "sed", "gsed", "perl") or w.startswith("-i"):
            targets.extend(x for x in words[i + 1:i + 4] if not x.startswith("-") and ALLOW_TEXT not in x
                           and ("/" in x or "." in x))
    names = sorted({_plain(t, 120) for t in targets if ALLOW_TEXT not in t})[:5]
    return ("Review gate note: this command writes a %s marker%s. The gate honours it only on the same line, for a "
            "local host or a sample value, and warns at every commit that uses it; the owner should check it."
            % (ALLOW_TEXT, " into %s" % ", ".join(names) if names else ""))


# --- the Claude Code guard and recorder hook ----------------------------------------------------

# Written text is judged as git reads config (engine _config_runs_program): PROGRAM_KEY, and
# pager.<command>, which also names a program.
PAGER_KEY = re.compile(r"(?i)^pager\..+$")
# Project settings keys that turn the guards off or point git and the gate elsewhere.
# Every variable the hooks or git read to find their programs counts, not only the gate's own switches.
CMD_RUNNING_TOOLS = {n: re.compile(p) for names, p in (
    (("awk", "gawk", "nawk", "mawk"), r"\bsystem\s*\(|\|\s*getline|\bprint[^;}]*\|"),
    (("m4", "gm4"), r"\b(?:e?syscmd)\b"),
    (("sqlite3",), r"\.(?:shell|system)\b")) for n in names}


def redirs_text(redirs):
    try:
        return " ".join(str(r) for r in redirs or ())
    except TypeError:
        return ""


SETTINGS_ENV = re.compile(r"^(?:GIT_(?!AUTHOR_|COMMITTER_).*|AI_.*|CONTENT_HYGIENE_BIN|CHECK_DEPS_BIN|PATH|PYTHON.*|BASH_ENV|ENV|ZDOTDIR|HOME)$")
GIT_DIR_FILES = (LEDGER, "ai-dotfiles-approved-tree", "ai-dotfiles-pushed-scanned", "ai-dotfiles-scanned-commits",
                 "ai-dotfiles-clone-baseline")


_HOME_OWNER = {}


def _home_owner_paths():
    """Real paths of the owner's own setup that decides which checks run or what runs as the
    owner: the whole shared folder (the gate's code, its releases, harness-exclude, trusted, team,
    the ledger copies), Claude Code's settings, hooks, agents, commands and session environment, the
    shell startup files, fieldbook's program, the git hook templates and the global git config."""
    home = os.path.expanduser("~")
    xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    key = (home, str(SHARED), xdg, os.environ.get("GIT_CONFIG_GLOBAL"), os.environ.get("ZDOTDIR"),
           os.environ.get("CLAUDE_ENV_FILE"))
    if key not in _HOME_OWNER:
        _HOME_OWNER.clear()
        _HOME_OWNER[key] = _read_home_owner_paths(home, xdg)
    return _HOME_OWNER[key]


def _read_home_owner_paths(home, xdg):
    claude = os.path.join(home, ".claude")
    folders = [str(SHARED), os.path.join(home, ".ai-rules"), os.path.join(claude, "hooks"),
               os.path.join(claude, "agents"), os.path.join(claude, "commands"),
               os.path.join(claude, "session-env"), os.path.join(home, ".fieldbook", "bin"),
               os.path.join(home, ".git-templates")]
    zdot = os.path.expanduser(os.environ.get("ZDOTDIR") or home)
    files = [os.path.join(home, ".gitconfig"), os.path.join(xdg, "git", "config"),
             os.path.join(home, ".claude.json"), os.path.join(home, ".bashrc"),
             os.path.join(home, ".bash_profile"), os.path.join(home, ".profile"),
             os.path.join(zdot, ".zshrc"), os.path.join(zdot, ".zshenv"), os.path.join(zdot, ".zprofile")]
    import glob
    files += glob.glob(os.path.join(claude, "settings*.json"))[:50]
    # The ai-dotfiles checkout install.sh ran from: what it installs becomes the hooks and the
    # gate at the next update. Its other worktrees are separate folders and stay editable.
    for record in ("source", os.path.join("data", "source-checkout")):
        source = (safefs.read_small(os.path.join(str(SHARED), record), 4096) or b"").decode("utf-8", "replace").strip()
        if os.path.isabs(source):
            folders += [os.path.join(source, n) for n in ("agents", "bin", "config", "engine", "hooks", "rules",
                                                           "shell", "skills")]
            files.append(os.path.join(source, "install.sh"))
    if os.environ.get("CLAUDE_ENV_FILE"):
        files.append(os.path.expanduser(os.environ["CLAUDE_ENV_FILE"]))
    if os.environ.get("GIT_CONFIG_GLOBAL"):
        files.append(os.path.expanduser(os.environ["GIT_CONFIG_GLOBAL"]))
    try:
        r = _git("/", "config", "--global", "--get", "init.templateDir")
        if r is not None and r.returncode == 0 and r.stdout.strip():
            folders.append(os.path.expanduser(r.stdout.strip()))
    except Exception:
        pass
    return ([os.path.realpath(f) for f in folders], [os.path.realpath(f) for f in files],
            os.path.realpath(claude))


def _folder_ids(folders):
    """(st_dev, st_ino) of each owner folder that exists."""
    ids = set()
    for f in folders:
        try:
            st = os.stat(f)
        except OSError:
            continue
        ids.add((st.st_dev, st.st_ino))
    return ids


def _inside_by_identity(path, ids):
    """Whether the nearest existing folder of path, or a folder above it, is one of ids. The file
    system decides, not the spelling: on a case-insensitive volume a name with U+212A or U+017F,
    or in another normalization form, is the same folder."""
    current = os.path.dirname(path)
    while True:
        try:
            st = os.stat(current)
        except OSError:
            st = None
        if st is not None and (st.st_dev, st.st_ino) in ids:
            return True
        parent = os.path.dirname(current)
        if parent == current:
            return False
        current = parent


def _named(path, folder, names):
    """True when path, as written or with links followed, is one of names in a folder named
    folder (any letter case)."""
    try:
        written = os.path.abspath(os.path.expanduser(str(path)))
        real = os.path.realpath(written)
    except (OSError, ValueError):
        return True
    for p in (written, real):
        name = unicodedata.normalize("NFC", os.path.basename(p)).casefold()
        parent = unicodedata.normalize("NFC", os.path.basename(os.path.dirname(p))).casefold()
        if parent == folder and name in names:
            return True
    return False


def _project_settings(path):
    """True for a .claude/settings.json or settings.local.json: Claude Code reads its env, hooks
    and disableAllHooks."""
    return _named(path, ".claude", ("settings.json", "settings.local.json"))


def _git_dir_part(real):
    """For a real path inside a git folder, the part of it below that folder (config,
    hooks/pre-commit...), else None. A git folder is one holding HEAD and objects/, or a linked
    worktree's folder holding HEAD and commondir."""
    parts = real.split("/")
    for n in range(len(parts) - 1, 0, -1):
        folder = "/".join(parts[:n]) or "/"
        if os.path.isfile(os.path.join(folder, "HEAD")) and (
                os.path.isdir(os.path.join(folder, "objects")) or os.path.isfile(os.path.join(folder, "commondir"))):
            return "/".join(parts[n:])
        if len(parts) - n >= 3:
            break
    return None


def owner_file(path, project_settings=True):
    """True for a file only the owner changes, links followed: anything under ~/.ai-rules (the
    gate's code and releases, harness-exclude, trusted, team, harness.off, the ledger copies), Claude
    Code's settings*.json, ~/.claude.json, hooks, agents, commands and session-env, the shell
    startup files, ~/.fieldbook/bin, ~/.git-templates, the global and XDG git config, in any git
    folder its config, its hooks and the gate's own files (the review ledger, the approved tree,
    the scanned-commit records), and with project_settings a project's .claude/settings*.json
    (the Write guard judges those by content instead). Folders are compared by file identity."""
    try:
        written = os.path.abspath(os.path.expanduser(str(path)))
        real = os.path.realpath(written)
    except (OSError, ValueError):
        return True
    folders, files, claude = _home_owner_paths()
    # The path as written too: a link inside ~/.ai-rules (bin to a release) is still the owner's.
    home_folders = [os.path.abspath(os.path.expanduser(p)) for p in ("~/.ai-rules", "~/.git-templates")]
    def same(a, b):
        if a.casefold() == b.casefold():
            return True
        try:
            return os.path.samefile(a, b)
        except OSError:
            return False

    def below(a, b):
        return a.casefold().startswith(b.rstrip("/").casefold() + "/")

    ids = _folder_ids(folders + home_folders)
    for p in (real, written):
        if any(same(p, f) for f in files) or any(same(p, f) or below(p, f) for f in folders + home_folders):
            return True
        if _inside_by_identity(p, ids):
            return True
        if same(os.path.dirname(p), claude) and re.match(r"(?i)^settings.*\.json$", os.path.basename(p)):
            return True
    if project_settings and _project_settings(written):
        return True
    # A repository's gate settings: a session that loosens them would commit past its own gate.
    if _named(written, ".harness", ("config.json",)):
        return True
    try:
        linked = os.stat(real).st_nlink > 1
    except OSError:
        linked = False
    if linked:
        # A second hard link to the hooks or config of the git folder of a repository the file
        # sits in is the same file under another name (one to an owner file is found above).
        if any(same(real, f) for f in _linked_git_files(os.path.dirname(real))):
            return True
    # Letter case is ignored throughout: on a case-insensitive volume .Git/Config is .git/config.
    name = os.path.basename(real).casefold()
    if name in {f.casefold() for f in GIT_DIR_FILES} or name.startswith("ai-dotfiles-"):
        return True
    inner = _git_dir_part(real)
    inner = inner.casefold() if inner is not None else None
    return inner is not None and (inner in ("config", "config.worktree") or inner.startswith("hooks/")
                                  or inner == "hooks" or inner.startswith("ai-dotfiles-"))


def _linked_git_files(folder):
    """The config files and hooks of the git folders of the repositories holding folder."""
    import glob
    found, seen = [], set()
    while folder and folder not in seen:
        seen.add(folder)
        dotgit = os.path.join(folder, ".git")
        dirs = []
        if os.path.isdir(dotgit):
            dirs.append(dotgit)
        elif os.path.isfile(dotgit):
            data = (safefs.read_small(dotgit, 4096) or b"").decode("utf-8", "replace").strip()
            if data.startswith("gitdir:"):
                inner = os.path.join(folder, data[len("gitdir:"):].strip())
                dirs.append(inner)
                common = (safefs.read_small(os.path.join(inner, "commondir"), 4096) or b"").decode(
                    "utf-8", "replace").strip()
                if common:
                    dirs.append(os.path.join(inner, common))
        for d in dirs:
            found += [os.path.join(d, "config"), os.path.join(d, "config.worktree")]
            found += glob.glob(os.path.join(d, "hooks", "*"))[:200]
        folder = os.path.dirname(folder) if os.path.dirname(folder) != folder else None
    return found


def _record_here(cwd):
    """Read the review stamps of the repository holding cwd into the ledger now."""
    top = toplevel(cwd) if cwd else None
    if top is None or gate_mode(top) == "off" or _reviews_state(top) != "ok":
        return
    review_check(top, fingerprint(top), staged_blobs(top), quiet=True)


def event_hook(stdin):
    """The Claude Code hook for Write, Edit and NotebookEdit, command-running MCP tools,
    ConfigChange, SessionStart, Stop and SessionEnd. Before a Write or Edit: hold back one on a
    file only the owner changes (owner_file), a project settings change that turns the guards off
    (_unsafe_settings), or text git would read as config that runs a program; no Bash hook sees
    those tools. Before an MCP tool that runs a command in a terminal: hold it. On a project or
    local settings change: block the reload when it turns the guards off. After a write under
    .harness/reviews: record the stamp in the ledger at once. At session start: record what
    harness-exclude and trusted hold (confirmed_lines), read the stamps and name project
    settings that turn the guards off; at each stop the same, at session end forget the session.
    Exit 2 holds the tool call or the reload, and so does an error while judging one."""
    event = None
    try:
        payload = json.load(stdin)
    except (ValueError, UnicodeDecodeError):
        return 2
    if not isinstance(payload, dict):
        return 2
    event = payload.get("hook_event_name")
    tool = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
    sid = payload.get("session_id")
    try:
        if event == "PreToolUse":
            name = payload.get("tool_name")
            if isinstance(name, str) and name.startswith("mcp__"):
                command_keys = ("command", "commands", "script", "shell", "code")
                # The owner's MCP servers name their tools; a read_, list_ or get_ tool without a
                # command field only reads (reading the terminal panel runs nothing).
                reads = re.match(r"(?i)^(?:read|list|get)_", name.rsplit("__", 1)[-1]) is not None
                terminal = "terminal" in name.casefold() and not reads
                command_input = any(k in tool for k in command_keys)
                if terminal or command_input:
                    sys.stderr.write("Held back: %s can run a command where the Claude Code command guard does not "
                                     "see it. Use the Bash tool, or ask the owner to run it.\n" % _plain(name, 100))
                    return 2
                return 0
            value = tool.get("file_path") if isinstance(tool.get("file_path"), str) else tool.get("notebook_path")
            target = None
            if isinstance(value, str) and value:
                expanded = os.path.expanduser(value)
                target = expanded if os.path.isabs(expanded) else os.path.join(cwd or "/", expanded)
            # Where the path leads now, links resolved; checked again at the end (see below).
            first = os.path.realpath(target) if target is not None else None
            after = _text_after(target, tool)
            texts = [t for t in (after, tool.get("new_string"), tool.get("new_source")) if isinstance(t, str)]
            if any(_config_runs_program(t) for t in texts):
                sys.stderr.write("Held back: the new text is git config that loads another config file or names a "
                                 "program git runs (hooksPath, include, fsmonitor, an alias with !, a filter, pager, "
                                 "editor, credential helper and the like). Only the owner makes that change, in a "
                                 "terminal.\n")
                return 2
            if target is None:
                return 0
            if owner_file(target, project_settings=False):
                sys.stderr.write("Held back: %s is a file only the owner changes (anything under ~/.ai-rules, "
                                 "Claude Code's settings, hooks, agents and commands, ~/.claude.json, the shell startup "
                                 "files, ~/.git-templates, the global git config, or a git folder's config, hooks and "
                                 "the commit gate's records). Ask the owner to make this change in a terminal. To lift "
                                 "a block yourself, fix the finding and review again with /precommit.\n"
                                 % _plain(value, 300))
                return 2
            if _project_settings(target):
                why = _unsafe_settings(after, _read_file(target, 1 << 20))
                if why:
                    sys.stderr.write("Held back: this change to %s %s. Only the owner makes that change.\n"
                                     % (_plain(value, 300), why))
                    return 2
            # A link on the path that changed while the guard looked may now lead to an owner
            # file. A swap after the hook returns and before the tool writes stays out of reach.
            if os.path.realpath(target) != first:
                sys.stderr.write("Held back: %s changed where it leads while the guard checked it. Try again.\n"
                                 % _plain(value, 300))
                return 2
            return 0
        if event == "ConfigChange":
            source = payload.get("source")
            if source in ("project_settings", "local_settings"):
                # file_path is optional in the hook input: without it, the file the source names.
                path = payload.get("file_path")
                if not isinstance(path, str):
                    path = os.path.join(cwd or "/", ".claude", "settings.json" if source == "project_settings"
                                        else "settings.local.json")
                gone = isinstance(path, str) and not os.path.lexists(path)
                text = _read_file(path, 1 << 20)
                # The owner edits hooks there too and the reload cannot say who wrote: judged on the
                # switches alone (the Write guard and the Bash hook stop a session writing hooks).
                if not gone and _unsafe_settings(text, text):
                    sys.stderr.write("Blocked: a project settings change turns the guards off.\n")
                    return 2
            return 0
        if event == "PostToolUse":
            value = tool.get("file_path")
            if isinstance(value, str) and "/.harness/reviews/" in value.replace("\\", "/") and value.endswith(".json"):
                _record_here(os.path.dirname(value))
            return 0
        if event == "SessionStart":
            session_start(sid, cwd)
            _record_here(cwd)
            for name in ("settings.json", "settings.local.json"):
                path = os.path.join(cwd or "/", ".claude", name)
                text = _read_file(path, 1 << 20)
                why = os.path.lexists(path) and _unsafe_settings(text, text, existing=True)
                if why:
                    # Plain stdout on SessionStart reaches Claude, which can tell the owner.
                    print("Warning for the owner: %s %s. Check that file before trusting this session's "
                          "commits." % (_plain(path, 300), why))
        elif event == "Stop":
            session_touch(sid)
            _record_here(cwd)
        elif event == "SessionEnd":
            session_end(sid)
    except Exception:
        log({"event": "error", "error": traceback.format_exc()})
        return 2 if event in ("PreToolUse", "ConfigChange") else 0
    return 0


def _text_after(target, tool):
    """The whole text a Write or Edit leaves in target: Write's content, or Edit's replacement
    applied to the file on disk (None when it cannot be applied, which Claude Code refuses too)."""
    if isinstance(tool.get("content"), str):
        return tool["content"]
    old, new = tool.get("old_string"), tool.get("new_string")
    if target is None or not isinstance(old, str) or not isinstance(new, str):
        return None
    data = _read_file(target, 8 << 20) if os.path.lexists(target) else b""
    if data is None:
        return None
    text = data.decode("utf-8", "replace").replace("\r\n", "\n")
    if old == "":
        return new if not text else None
    if old not in text:
        return None
    return text.replace(old, new) if tool.get("replace_all") else text.replace(old, new, 1)


def _read_file(path, limit):
    """Bytes of the regular file path leads to, links followed, or None (missing, not a regular
    file, larger than limit, unreadable)."""
    try:
        return safefs.read_small(os.path.realpath(path), limit) if isinstance(path, str) else None
    except (OSError, ValueError):
        return None


def _unsafe_settings(new, old, existing=False):
    """Why Claude Code settings text turns the guards off, or "": disableAllHooks, an env entry
    for git or the gate (SETTINGS_ENV), or hooks or a status line command that differ from old
    (they run commands outside the Bash hook). Text that is not a JSON object is unsafe, since
    the guard cannot read it, and so is new None (an edit it cannot apply). new and old are str,
    bytes or None."""
    def load(text):
        if isinstance(text, bytes):
            text = text.decode("utf-8", "replace")
        try:
            return json.loads(text) if isinstance(text, str) else None
        except ValueError:
            return None
    if new is None:
        return "cannot be read or applied by the guard"
    data, before = load(new), load(old)
    if not isinstance(data, dict):
        return "is not a JSON object the guard can read"
    if data.get("disableAllHooks") not in (None, False):
        return "sets disableAllHooks, which turns every hook off"
    env = data.get("env")
    if env is not None and not isinstance(env, dict):
        return "has an env the guard cannot read"
    named = sorted(k for k in env or () if SETTINGS_ENV.match(str(k)))
    if named:
        return "sets %s in env, which changes what git and the commit gate do" % _plain(", ".join(named), 200)
    before = before if isinstance(before, dict) else {}
    for key in ("hooks", "statusLine"):
        if existing and key in data:
            return "sets %s, which runs commands outside the command guard" % key
        if data.get(key) != before.get(key):
            return "changes %s, which runs commands outside the command guard" % key
    return ""


def _config_runs_program(text):
    """Whether git, reading text as a config file, finds a key that loads another config or
    names a program it runs (PROGRAM_KEY, pager.*; an alias only when it starts with !). Git's
    own parser decides, so spacing, case, quoting and line continuations read as git reads
    them; text git cannot parse is not config git would load."""
    if "[" not in text:
        return False                      # no section header: git finds no key
    git = gitsafe.git_binary()
    if not git:
        return False
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", errors="surrogatepass") as fh:
            fh.write(text)
            fh.flush()
            run = subprocess.run([git, "config", "--file", fh.name, "--no-includes", "-z", "--get-regexp", "."],
                                 capture_output=True, timeout=_budget(3), env=gitsafe._env(), cwd="/",
                                 stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return True
    except OSError:
        return False
    for item in run.stdout.decode("utf-8", "replace").split("\0"):
        key, _, value = item.partition("\n")
        if PROGRAM_KEY.match(key) or PAGER_KEY.match(key):
            if not key.lower().startswith("alias.") or value.lstrip().startswith("!"):
                return True
    return False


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


CLAUDE_DIRS = ("~/.local/bin", "~/.claude/local", "~/.npm-global/bin", "~/.bun/bin", "/opt/homebrew/bin",
               "/usr/local/bin", "/usr/bin", "/bin")


def _claude():
    """The claude program from the folder the installer recorded (~/.ai-rules/data/claude-path),
    or with no record from a fixed list of install folders, never from an inherited PATH entry: an active virtualenv
    or a folder in the repository could put another program first."""
    raw = safefs.read_small(SHARED / "data" / "claude-path", 4096)
    recorded = raw.decode("utf-8", "replace").strip() if raw else ""
    # The installer's record, when there is one, is the answer: a fixed folder holding some other
    # claude is not a fallback for it.
    dirs = [recorded] if recorded.startswith("/") else [os.path.expanduser(d) for d in CLAUDE_DIRS]
    return shutil.which("claude", path=os.pathsep.join(dirs))


def _status_lines(top, fp):
    """(block, lines) describing the stamp for fp and the findings the ledger holds for what is staged."""
    lines = ["fingerprint %s" % fp, "stamp       %s" % stamp_path(top, fp).relative_to(top)]
    state, info, checked = review_check(top, fp, staged_blobs(top, timeout=CLI_GIT_TIMEOUT))
    block = any(b for b, _ in checked)
    if state == "ok":
        counts = info["qc"]["counts"]
        lines.append("verdict     %s" % ("blocked" if block else "ok"))
        lines.append("qc          %s (%d pass, %d fail, %d rare)" % (
            info["qc"]["status"], counts["pass"], counts["fail"], counts["rare"]))
        lines.append("security    %s (%d finding%s)" % (info["security"]["status"], len(info["security"]["findings"]),
                                                       "" if len(info["security"]["findings"]) == 1 else "s"))
        return block, lines + ["  " + m for _, m in checked]
    if state == "malformed":
        lines.append("verdict     malformed stamp, ignored: %s" % "; ".join(info))
    elif state == "stale":
        lines.append("verdict     the last review was for other changes; " + NOT_RUN)
    else:
        lines.append("verdict     " + NOT_RUN)
    if block:
        lines.append("            and blocked by findings already on record:")
    return block, lines + ["  " + m for _, m in checked]


def _accept_cli(top, ids, everything, out):
    """`harness review --accept ID[,ID...]` or `--accept-all`: the owner's decision, typed in a terminal."""
    ok, why = owner_terminal()
    if not ok:
        out("harness review --accept records your decision, as the owner, to accept the risk of a finding. Run it "
            "yourself in a terminal, outside Claude Code; it asks you to confirm (not run here: %s)." % why)
        return 2
    pending = accept(top, ids, everything, dry_run=True)
    if not pending:
        out("review: no open finding in the review ledger of %s matches %s" % (top, ", ".join(ids) or "anything"))
        return 1
    out("Open findings in the review ledger of %s:" % top)
    for key, e in pending:
        out("  %s  %s (review %s)" % (key, _finding(e), e["stamp"][:12]))
    out("Accept the risk of %s as the owner? Type yes to confirm: " % (
        "this finding" if len(pending) == 1 else "these %d findings" % len(pending)))
    # The answer comes from the terminal itself, never from a pipe into stdin.
    try:
        fd = _owner_tty()
        if fd is None:
            raise OSError("no controlling terminal")
        with os.fdopen(fd, "r") as tty:
            answer = tty.readline()
    except (OSError, KeyboardInterrupt):
        answer = ""
    if answer.strip().lower() != "yes":
        out("review: nothing accepted")
        return 1
    try:
        done = accept(top, [k for k, _ in pending])
    except OwnerOnly as exc:
        out("review: nothing accepted (%s)" % exc)
        return 2
    out("review: accepted %d finding%s; commits that stage those files are no longer held by them" % (
        len(done), _plural(len(done))))
    return 0


def _repair_cli(top, out):
    """`harness review --repair-ledger`: the owner puts the ledger and its copy back in step."""
    ok, why = owner_terminal()
    if not ok:
        out("harness review --repair-ledger is the owner's to run, in a terminal outside Claude Code (not run "
            "here: %s)." % why)
        return 2
    count = repair_ledger(top)
    if count is None:
        out("harness review: %s has no git folder for a ledger" % top)
        return 1
    out("review: the review ledger of %s and its copy agree again; %d finding%s open" % (top, count, _plural(count)))
    return 0


def _reject(top, fp):
    """Move a malformed stamp aside, so nothing reads it as a review."""
    path = stamp_path(top, fp)
    try:
        safefs.inside(top, path)
        os.replace(str(path), str(path) + ".rejected")
    except (safefs.Unsafe, OSError):
        pass


def cli(target, status_only=False, out=print, accept_ids=None, accept_all=False, repair=False):
    """`harness review [--status | --accept ID[,ID...] | --accept-all] [DIR]`. Exit 0 done or
    nothing to do, 1 the stamp or the ledger blocks the commit, the review did not produce a valid
    stamp, or nothing was accepted, 2 Claude Code cannot run the review or may not (a repository
    you have not trusted), or --accept was not run in a terminal, 3 not a git repository."""
    top = toplevel(target, timeout=CLI_GIT_TIMEOUT)
    if top is None:
        out("harness review: %s is not in a git repository" % target)
        return 3
    if accept_ids is not None or accept_all:
        return _accept_cli(top, accept_ids or [], accept_all, out)
    if repair:
        return _repair_cli(top, out)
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
