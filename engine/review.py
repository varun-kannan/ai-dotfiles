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
# The review ledger, in the repository's common git folder.
LEDGER = "ai-dotfiles-review-ledger.json"
LEDGER_STATUSES = ("open", "accepted", "cleared")
LEDGER_KEEP = 180 * 86400
LEDGER_REVIEWS = 500
LEDGER_BYTES = 8_000_000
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
    if repo_filters(top, timeout=timeout):
        return use(None)
    r = _git(top, "rev-parse", "--git-path", "index", timeout=timeout)
    if r is None or r.returncode != 0:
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
                return use(None)
        return use(index)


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


def known_blobs(top, timeout=HOOK_GIT_TIMEOUT):
    """Blobs a merge, cherry-pick, revert or rebase in progress brings from commits that exist
    already: those of HEAD and of every commit its state files name that git confirms is a
    commit. Empty when none is in progress. A state file that names no commit is ignored, so a
    forged one changes nothing."""
    r = _git(top, "rev-parse", "--git-dir", timeout=timeout)
    if r is None or r.returncode != 0 or not r.stdout.strip():
        return set()
    gitdir = Path(r.stdout.strip())
    gitdir = gitdir if gitdir.is_absolute() else Path(top) / gitdir
    refs = []
    for name in STATE_FILES:
        data = safefs.read_small(gitdir / name, 65536) or b""
        for word in data.decode("ascii", "replace").split():
            if HEX.match(word) and _is_commit(top, word):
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


def blocking(data, accepted=()):
    """The open critical or high findings of a valid stamp, less those the owner accepted in the
    ledger (accepted: ledger keys)."""
    return [f for f in data["security"]["findings"] if f["severity"] in BLOCKING and f["status"] == "open"
            and _key(data["fingerprint"], f["id"]) not in accepted]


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

def _key(fp, fid):
    return "%s:%s" % (fp[:16], _plain(fid, 40))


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
                or not isinstance(e.get("blobs"), list) or not all(isinstance(b, str) for b in e["blobs"])):
            return "has an entry that is not in the ledger format"
    for r in reviews.values():
        if (not isinstance(r, dict) or not _number(r.get("created")) or not _number(r.get("recorded"))
                or not isinstance(r.get("paths"), list) or not all(isinstance(p, str) for p in r["paths"])):
            return "has a review that is not in the ledger format"
    return None


def load_ledger(top):
    """(path, ledger, problem). problem says why a ledger file there could not be used; the
    ledger is then empty and is filled again from the stamps."""
    path = ledger_path(top)
    if path is None:
        return None, _empty_ledger(), None
    raw = safefs.read_text(path.parent, path, limit=LEDGER_BYTES)
    if raw is None:
        if safefs.exists(path.parent, path):
            return path, _empty_ledger(), "cannot be read (not a regular UTF-8 file, or too big)"
        return path, _empty_ledger(), None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return path, _empty_ledger(), "is not valid JSON"
    problem = _ledger_problem(data)
    return (path, _empty_ledger(), problem) if problem else (path, data, None)


def save_ledger(path, ledger):
    """Write the ledger, without what has been closed for half a year."""
    cutoff = time.time() - LEDGER_KEEP
    entries = {k: e for k, e in ledger["entries"].items()
               if e["status"] == "open" or (e.get("closed") or e["seen"]) >= cutoff}
    reviews = dict(sorted(ledger["reviews"].items(), key=lambda kv: kv[1]["recorded"])[-LEDGER_REVIEWS:])
    data = {"version": 1, "entries": entries, "reviews": reviews}
    safefs.write_text(path.parent, path, json.dumps(data, indent=1, sort_keys=True) + "\n")


def _record(top, ledger, found, fp, staged, tracked):
    """Put the open critical or high findings of the stamps in found into the ledger, record
    which files the stamp for fp (the changes being checked, staged) reviewed, and clear what a
    newer review of other changes covered. True when the ledger changed."""
    now = time.time()
    entries, reviews = ledger["entries"], ledger["reviews"]
    changed = False
    for sfp, data in found:
        created = _created(data) or int(now)
        current = sfp == fp and staged is not None
        for f in blocking(data):
            key = _key(sfp, f["id"])
            entry = entries.get(key)
            if entry is None:
                entry = entries[key] = {"stamp": sfp, "id": _plain(f["id"], 40), "severity": f["severity"],
                                        "title": _plain(f["title"]), "file": _norm_file(top, f["file"]),
                                        "line": f["line"], "created": created, "seen": now, "status": "open",
                                        "blobs": [], "closed": None, "by": ""}
                changed = True
            if current and not entry["blobs"]:
                blob = (staged.get(entry["file"]) or (None, None, None))[1]
                if blob and not _zero(blob):
                    entry["blobs"] = [blob]
                    changed = True
        if current and sfp not in reviews and tracked is not None and sfp + ".json" not in tracked:
            reviews[sfp] = {"created": created, "recorded": now, "paths": sorted(staged)}
            changed = True
    for entry in entries.values():
        if entry["status"] != "open":
            continue
        for rfp, r in reviews.items():
            if (rfp != entry["stamp"] and r["created"] >= entry["created"] and r["recorded"] >= entry["seen"]
                    and (not entry["file"] or entry["file"] in r["paths"])):
                entry.update(status="cleared", closed=now, by=rfp[:12])
                changed = True
                break
    return changed


def _ledger_hits(ledger, staged, skip):
    """The open ledger entries a commit of staged holds: on a file it adds or changes, or with
    content it carries under any name. With staged None (git could not list it) every one."""
    live = {p: v[1] for p, v in (staged or {}).items() if not _zero(v[1])}
    blobs = set(live.values())
    hits = []
    for key, e in sorted(ledger["entries"].items(), key=lambda kv: (kv[1]["created"], kv[0])):
        if e["status"] != "open" or key in skip:
            continue
        if staged is None or not e["file"] or e["file"] in live or blobs.intersection(e["blobs"]):
            hits.append(e)
    return hits


def review_check(top, fp, staged, quiet=False):
    """(state, info, [(blocks, message)]) from the review stamps and the ledger for a commit of
    staged (staged_blobs) in top. fp is its fingerprint, None when it could not be read. state
    and info are load_stamp's for fp ("unread" without fp, "unsafe" when the review folder
    cannot be read safely). quiet: blocking lines only."""
    path, ledger, problem = load_ledger(top)
    lines = []
    if problem and not quiet:
        lines.append((False, "the review ledger %s %s; open findings are read again from the stamps" % (path, problem)))
    folder = _reviews_state(top)
    found = stamps(top) if folder == "ok" else []
    if fp is None:
        state, info = "unread", None
    elif folder == "unsafe":
        state, info = "unsafe", None
    else:
        state, info = load_stamp(top, fp)
    if state == "ok" and not any(f == fp for f, _ in found):
        found.insert(0, (fp, info))
    tracked = _tracked_stamps(top) if found else set()
    changed = _record(top, ledger, found, fp, staged, tracked)
    accepted = {k for k, e in ledger["entries"].items() if e["status"] == "accepted"}
    shown = set()
    if state == "ok":
        lines.extend(_verdict_lines(info, accepted))
        shown = {_key(fp, f["id"]) for f in blocking(info, accepted)}
    hits = _ledger_hits(ledger, staged, shown)
    if hits:
        lines.append((True, "%d open critical or high security finding%s from an earlier review, on files or content "
                            "staged now (the review ledger in the git folder):" % (len(hits), _plural(len(hits)))))
        lines.extend((True, "  %s (review %s)" % (_finding(e), e["stamp"][:12])) for e in hits)
        lines.append((True, "the staged changes are not the ones reviewed: " + AGAIN + " (or `harness review` in a "
                            "terminal), or " + _accept_hint([e["id"] for e in hits])))
    if folder == "unsafe":
        # A stamp written through the link (os.path follows it) means a review was attempted.
        attempted = fp is not None and os.path.exists(str(stamp_path(top, fp)))
        text = (".harness or .harness/reviews in %s is a symlink or not a plain folder, so review stamps there "
                "cannot be read safely; remove the link, make .harness a plain folder and review again" % top)
        if attempted:
            lines.append((True, text))
        elif not quiet:
            lines.append((False, text))
    if changed and path is not None:
        try:
            save_ledger(path, ledger)
        except (safefs.Unsafe, OSError) as exc:
            if not quiet:
                lines.append((False, "the review ledger %s could not be written (%s)" % (path, _plain(exc))))
    return state, info, lines


def accept(top, ids=(), everything=False, dry_run=False):
    """Mark the open ledger findings with these ids (a finding id such as S1, or a ledger key)
    accepted, or every open one. Records what the stamps hold first. Returns [(key, entry)]."""
    fp = fingerprint(top, timeout=CLI_GIT_TIMEOUT)
    review_check(top, fp, staged_blobs(top, timeout=CLI_GIT_TIMEOUT))
    path, ledger, _ = load_ledger(top)
    if path is None:
        return []
    wanted = {i.strip().lower() for i in ids if i.strip()}
    done = [(k, e) for k, e in sorted(ledger["entries"].items())
            if e["status"] == "open" and (everything or e["id"].lower() in wanted or k.lower() in wanted)]
    if done and not dry_run:
        now = time.time()
        for _, e in done:
            e.update(status="accepted", closed=now, by="owner")
        save_ledger(path, ledger)
    return done


# --- the git hook ---------------------------------------------------------------------------

def skip_file_counts(root):
    """True when a .harness-skip at root keeps the engine out: it is yours, so untracked, or in a
    repository you trust. One that came with someone else's repository does not switch it off."""
    if not os.path.lexists(os.path.join(str(root), ".harness-skip")):
        return False
    from . import generate
    return generate.is_trusted(Path(root)) or not generate._tracked_any(Path(root), ".harness-skip")


def gate_exclusion(top):
    """"listed" (the repo, or the project it belongs to, is in ~/.ai-rules/harness-exclude),
    "skip" (a .harness-skip that counts) or "none"."""
    patterns = project.load_excludes(SHARED / "harness-exclude")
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


def _scan_into(gate, levels, name, data, deadline, out):
    for level, line, col, rule, message in gate.scan_bytes(name, data, deadline=deadline):
        blocks = level == "HARD" and (rule != "conflict" or levels.get("conflict", "block") == "block")
        out.append((blocks, "%s  %s:%d:%d  %s" % (rule, _plain(name), line, col, message)))


def content_check(top, index=None, staged=None, worktree=None, budget=CONTENT_BUDGET):
    """(lines, gaps): lines are [(blocks, message)] for secrets and conflict markers in what a
    commit from this index records: the staged blobs that differ from HEAD (a mode change alone
    is not new content) and from what a merge, cherry-pick or rebase in progress brings. With
    worktree "tracked" also changed tracked files on disk, with "all" untracked ones as well.
    gaps says what could not be checked. Secret values are never part of a message."""
    gate = _commit_gate()
    if gate is None:
        return [], ["the secret and conflict scan (bin/commit-gate) is not installed"]
    levels = _levels(top, gate)
    deadline = time.monotonic() + budget
    out, gaps = [], []
    if staged is None:
        staged = staged_blobs(top, index)
    if staged is None:
        return [], ["git could not list the staged changes"]
    known = known_blobs(top)
    items = [(p, new) for p, (old, new, mode) in sorted(staged.items())
             if mode not in ("120000", "160000") and not _zero(new) and new != old and new not in known]
    data = _cat_blobs(top, [sha for _, sha in items], gate.MAX_BYTES + 1)
    for name, sha in items:
        if sha not in data:
            gaps.append("%s could not be read from git" % _plain(name))
            continue
        _scan_into(gate, levels, name, data[sha], deadline, out)
    if worktree:
        if repo_filters(top):
            gaps.append("this repository's git config names a filter program, so the working tree was not read")
            return out, gaps
        changed = worktree_changes(top, untracked=worktree == "all")
        if changed is None:
            gaps.append("git could not list the changed files in the working tree")
        elif len(changed) > MAX_WORKTREE_FILES:
            gaps.append("more than %d changed or untracked files in the working tree" % MAX_WORKTREE_FILES)
        else:
            for name in changed:
                blob = safefs.read_bytes(top, Path(top) / name, gate.MAX_BYTES + 1)
                if blob is not None:          # a symlink, a folder or something else that is not a file
                    _scan_into(gate, levels, name, blob, deadline, out)
    return out, gaps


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


def gate_check(top, index, fp, mode, worktree=None):
    """Everything that blocks a commit from this index of top: review findings (the stamp for fp
    and the ledger), secrets and conflict markers. {"held", "notes", "gaps", "state", "info"};
    held and notes are messages, gaps what could not be checked."""
    staged = staged_blobs(top, index)
    state, info, lines = review_check(top, fp, staged, quiet=mode == "quiet")
    content, gaps = content_check(top, index, staged, worktree)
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
WRAPPERS = {"command", "exec", "nohup", "builtin", "nice", "sudo", "doas", "timeout", "stdbuf", "ionice", "chronic",
            "caffeinate", "unbuffer", "setsid", "flock", "nocorrect", "noglob", "function", "coproc", "arch"}
# Programs that run a command whose arguments they make up: what they run cannot be read here.
RUNNERS = {"xargs", "parallel", "find", "watch", "entr", "fd", "script"}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "mksh", "fish", "busybox", "ash", "csh", "tcsh"}
INTERPRETER = re.compile(r"^(?:python[0-9.]*|pypy[0-9.]*|node|nodejs|deno|bun|perl[0-9.]*|ruby[0-9.]*|php[0-9.]*|"
                         r"osascript|tclsh|lua[0-9.]*|Rscript|awk|gawk)$")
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
    "merge-tree", "merge-file", "merge-base", "name-rev", "show-ref", "verify-commit", "repack", "prune", "fsck"}
# Git commands that write commits or move branches without the pre-commit hook.
WRITERS = {"merge", "pull", "cherry-pick", "revert", "rebase", "am", "commit-tree", "update-ref", "write-tree",
           "mktree", "read-tree", "update-index", "replace", "filter-branch", "fast-import", "symbolic-ref",
           "filter-repo", "subtree"}
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
VARIABLE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
# What only the owner decides, in a terminal: accepting a finding, the ledger itself, and the
# switches that turn the gate down for a repository.
OWNER_ONLY = re.compile(r"(?is)\breview\b.*--accept|review-ledger|harness-exclude|harness\.off|\.ai-rules/trusted"
                        r"|\bharness\s+trust\b")
_MISSING = object()


def _parse(command):
    """[(words, redirections)] for each simple command, None when it does not parse as shell words."""
    lex = shlex.shlex(command, posix=True, punctuation_chars="();<>|&\n")
    lex.whitespace = " \t\r"
    try:
        tokens = list(lex)
    except ValueError:
        return None
    out, words, redirs, i = [], [], [], 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in SEPARATORS:
            if words or redirs:
                out.append((words, redirs))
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
        out.append((words, redirs))
    return out


def _simple_commands(command):
    """The command split into simple commands (lists of words), with redirections dropped.
    None when it does not parse as shell words."""
    parsed = _parse(command)
    return None if parsed is None else [w for w, _ in parsed if w]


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
            elif name == "--no-verify":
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
    if sub == "stash":
        return not plain or plain[0] in ("push", "save", "create", "store")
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
    if sub in ("push", "fetch"):
        return bool(plain) and plain[0] in (".", "./")
    if sub == "config":
        text = " ".join(args).lower()
        return (any(k in text for k in ("alias.", "hookspath", "include", "core.worktree"))
                and not any(a in ("--get", "--get-all", "--get-regexp", "--list", "-l", "--show-origin") for a in args))
    return False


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

    def expand(self, word):
        """word with $NAME and ${NAME} filled in from what the command set, or None when it holds
        an expansion the hook cannot know (a command substitution, $@, an unset variable)."""
        if "$" not in word and "`" not in word:
            return word
        if "`" in word:
            return None
        out = VARIABLE.sub(lambda m: self.vars.get(m.group(1) or m.group(2), "\0"), word)
        return None if "\0" in out or "$" in out else out

    def opaque(self, folder=_MISSING):
        self.actions.append({"kind": "opaque", "folder": self.folder if folder is _MISSING else folder, "env": {}})

    def run(self, command, depth=0):
        if depth > 4:
            self.opaque()
            return
        parsed = _parse(command)
        if parsed is None:
            # bash would not run what shlex cannot split either, unless it is shell syntax shlex
            # does not know; anything that looks like it starts git counts as unreadable.
            if re.search(r"git|eval|\$|`|\bsh\b|bash|zsh", command):
                self.opaque()
            return
        for words, redirs in parsed:
            if words:
                self.simple(words, redirs, depth)

    def simple(self, words, redirs, depth):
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
                if name.startswith("GIT_"):
                    self.exported[name] = value
            return
        self.command(words[i:], env, redirs, depth)

    def script(self, path, shell=False):
        """A script file the command runs: unreadable when it is a shell script that names git."""
        full = os.path.join(self.folder or self.cwd, os.path.expanduser(path))
        data = safefs.read_small(full, 1 << 20)
        if data is None:
            return
        if not shell and not (path.endswith(".sh") or re.match(rb"#![^\n]*\b(?:ba|z|da|k|mk|a)?sh\b", data)):
            return
        if b"git" in data:
            self.opaque()

    def command(self, words, env, redirs, depth):
        while words and words[0] in KEYWORDS:
            words = words[1:]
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
        if first is None:
            self.opaque()                 # the program is a variable or a command substitution
            return
        name, rest = os.path.basename(first), words[1:]
        if name in ("export", "declare", "typeset", "local", "readonly"):
            for word in rest:
                if ASSIGNMENT.match(word):
                    self.simple([word], [], depth)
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
                self.folder = None if target is None or self.folder is None else os.path.join(
                    self.folder, os.path.expanduser(target))
            return
        if name == "eval":
            if any(self.expand(w) is None for w in rest):
                self.opaque()
            else:
                self.run(" ".join(rest), depth + 1)
            return
        if name in ("source", ".", "alias") or name in RUNNERS:
            if name in ("source", ".") or any(GIT_NAME.match(os.path.basename(w)) or "$" in w or "`" in w
                                              or os.path.basename(w) in SHELLS or w == "eval" for w in rest):
                self.opaque()
            return
        if name == "env":
            self.env_command(rest, env, redirs, depth)
            return
        if name in WRAPPERS:
            for j, word in enumerate(rest):
                base = os.path.basename(word)
                if (GIT_NAME.match(base) or base in SHELLS or base in ("eval", "env") or base in RUNNERS
                        or INTERPRETER.match(base) or "$" in word or "`" in word):
                    self.command(rest[j:], env, redirs, depth)
                    return
            return
        if name in SHELLS:
            flags = [a for a in rest if a.startswith("-") and not a.startswith("--")]
            if any("c" in f[1:] for f in flags):
                at = next(j for j, a in enumerate(rest) if a.startswith("-") and not a.startswith("--") and "c" in a[1:])
                if at + 1 >= len(rest):
                    return
                code = rest[at + 1]
                if "$" in code or "`" in code:
                    self.opaque()
                else:
                    self.run(code, depth + 1)
                return
            files = [a for a in rest if not a.startswith("-")]
            if files:
                self.script(files[0], shell=True)
            else:
                self.opaque()             # reads its commands from stdin: a pipe, a here-string, a file
            return
        if INTERPRETER.match(name):
            code = None
            for j, a in enumerate(rest):
                if a in CODE_FLAGS and j + 1 < len(rest):
                    code = rest[j + 1]
                    break
                if a[:2] in CODE_FLAGS and len(a) > 2 and not a.startswith("--"):
                    code = a[2:]
                    break
            if code is not None and CODE_SIGNAL.search(code):
                self.opaque()
            elif code is None and not [a for a in rest if not a.startswith("-")] and name not in ("awk", "gawk"):
                self.opaque()             # code from stdin
            return
        if "/" in first:
            self.script(first)
        if GIT_NAME.match(name):
            self.git(name, rest, env, redirs, depth)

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
        inline, unknown_aliases = {}, False
        skips = "AI_HYGIENE_SKIP" in env or any(k.startswith("GIT_CONFIG") for k in env)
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
                    if value is None:
                        unknown_aliases = True
                        skips = True
                        continue
                    key, _, setting = value.partition("=")
                    key = key.lower()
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
                self.opaque(folder)
                return
            if sub in BUILTINS:
                break
            key = sub.lower()
            value = inline[key] if key in inline else self.repo_alias(folder or self.cwd, key)
            if value is _MISSING:
                if unknown_aliases:
                    self.opaque(folder)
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
        if sub == "commit":
            options = _commit_options(subargs)
            self.actions.append(dict(target, kind="commit", options=options, adds=list(self.adds),
                                     other=list(self.other), opaque=options["from_file"] or self.adds_opaque))
        elif sub in ("add", "stage"):
            if any(a.startswith("--pathspec-from-file") for a in subargs):
                self.adds_opaque = True
            self.adds.append((folder, subargs))
        if sub in ("am", "apply"):
            files = [a for a in subargs if not a.startswith("-")] + [t for op, t in redirs if op == "<"]
            self.actions.append(dict(target, kind="patch", files=files))
        if _writes(sub, subargs, folder):
            untracked = sub == "stash" and any(a in ("-u", "--include-untracked", "-a", "--all") for a in subargs)
            self.actions.append(dict(target, kind="write", sub=sub, untracked=untracked))
        if sub in INDEX_COMMANDS:
            self.other.append((folder, sub))


def analyze(command, cwd, aliases=None):
    """(actions, moved) for a shell command: see _Reader. moved: it changes folder on the way."""
    reader = _Reader(cwd, aliases)
    reader.run(command)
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


def owner_only(command):
    """The hold-back message for a command that takes a decision only the owner makes, else None."""
    words = " ".join(w for ws in (_simple_commands(command) or []) for w in ws)
    if not (OWNER_ONLY.search(command) or OWNER_ONLY.search(words)):
        return None
    return ("Held back: this command accepts review findings, changes the review ledger, or changes which "
            "repositories the commit gate trusts or leaves out (harness review --accept, harness trust, "
            "harness-exclude, harness.off). Those are the owner's decisions: ask them to run it themselves in a "
            "terminal. To lift a block yourself, fix the finding and review again with /precommit.")


# --- the Claude Code hook: checking what a command commits -----------------------------------

def _held(top, messages):
    return "Commit held back in %s by the pre-commit gate.\n%s" % (top, "\n".join(messages))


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
    top = toplevel(folder)
    if top is None:
        return None
    mode = gate_mode(top)
    if mode == "off":
        return None
    if mode == "on":
        prune(top)
    skips = options.get("no_verify") or commit.get("skips")
    current = fingerprint(top)
    same = [x for f, x in commit.get("other", []) if toplevel(f) == top]
    adds = [(f, args) for f, args in commit.get("adds", []) if toplevel(f) == top]
    if same or commit.get("opaque"):
        result = gate_check(top, None, current, mode, worktree="all")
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
            result = gate_check(top, None, current, mode, worktree="all")
            if result["held"]:
                return True, _held(top, result["held"])
            if skips:
                return True, _held(top, [_gaps_message(top, ["a filter in this repository's git config, or git was "
                                                             "too slow, so what this commit records is unknown"])])
            if mode == "quiet":
                return None
            return False, ("Review gate note for %s: the gate could not work out what this commit records (a filter "
                           "in this repository's git config, or git was too slow), so it was not checked. Stage the "
                           "changes on their own first, then /precommit." % top)
        fp, result = out[0]
    else:
        fp = current
        if fp == EMPTY:
            return None
        result = gate_check(top, None, fp, mode)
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
    if work:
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
    rank = {None: 0, "tracked": 1, "all": 2}
    cwd_top, committed = [], set()

    def at_cwd():
        if not cwd_top:
            cwd_top.append(toplevel(cwd))
        return cwd_top[0]

    def plan(top, level, skips, index=None):
        p = plans.setdefault(top, {"worktree": None, "indexes": set(), "skips": False})
        if rank[level] > rank[p["worktree"]]:
            p["worktree"] = level
        p["skips"] = p["skips"] or skips
        if index:
            p["indexes"].add(index)

    for action in actions:
        folder, index, unknown = _resolve(action, cwd)
        top = toplevel(folder)
        if top is None:
            # Not a repository yet (`git worktree add ../wt && cd ../wt`), or a folder the hook
            # could not work out: the files it can take come from here.
            top, unknown = at_cwd(), True
        if top is None:
            continue
        kind = action["kind"]
        if kind == "commit" and not unknown and index is None:
            committed.add(top)
            commit = dict(action, folder=folder)
            try:
                result = check_commit(commit)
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
        level = "all" if (kind == "opaque" or unknown or action.get("opaque") or action.get("untracked")) else "tracked"
        if kind == "commit":
            level = "all" if unknown else None
        plan(top, level, True, index)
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
                result = gate_check(top, index, fingerprint(top, index=index), mode, worktree=level)
                if result["held"] or result["gaps"]:
                    lines = list(result["held"]) + ([_gaps_message(top, result["gaps"])] if result["gaps"] else [])
                    held.append("Held back in %s: this command may write a commit without the git pre-commit hook "
                                "seeing it, or in a way this hook cannot read in advance, and the commit gate %s:\n%s"
                                % (top, "would block it" if result["held"] else "could not check it", "\n".join(lines))
                                + "\nRun the git commands directly (plain git add and git commit), after fixing what "
                                  "is listed.")
                    break
        except Exception:
            log({"event": "error", "error": traceback.format_exc()})
            held.append(_failed(top, True)[1])
    return held, notes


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


def hook(stdin, default_cwd=None):
    """PreToolUse on Bash. 2 with the reason on stderr holds the command back; 0 lets it run, with
    any warning as a systemMessage on stdout.

    The command is read for anything that may write a commit: git commit, an alias of it, other
    git commands that write commits or move branches without the pre-commit hook (merge,
    cherry-pick, stash, commit-tree, update-ref, rebase, worktree add...), and anything that
    may run git where the hook cannot read it (eval, sh -c "$x", a pipe into a shell, a
    variable as the program, xargs, inline code). For those the whole gate runs on every
    repository the command may reach, and the command is held back only when the gate would
    block. Nothing else costs more than reading the command. Errors of its own let a command
    the git hook will still see run, and hold back one that may skip it."""
    try:
        payload = json.load(stdin)
        if not isinstance(payload, dict) or payload.get("tool_name") not in (None, "Bash"):
            return 0
        command = (payload.get("tool_input") or {}).get("command")
        if not isinstance(command, str):
            return 0
        cwd = payload.get("cwd")
        cwd = cwd if isinstance(cwd, str) and cwd.startswith("/") else default_cwd or os.getcwd()
        refused = owner_only(command)
        if refused:
            sys.stderr.write(refused + "\n")
            return 2
        try:
            actions, moved = analyze(command, cwd, repo_aliases)
        except Exception:
            log({"event": "error", "error": traceback.format_exc()})
            actions, moved = ([{"kind": "opaque", "folder": cwd, "env": {}}] if "git" in command else []), False
        if not actions:
            return 0
        held, notes = run_checks(actions, cwd, moved)
        if held:
            sys.stderr.write("\n\n".join(held) + "\n")
            return 2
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
    if not sys.stdin.isatty():
        out("harness review --accept records your decision, as the owner, to accept the risk of a finding. Run it "
            "yourself in a terminal; it asks you to confirm.")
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
    try:
        answer = sys.stdin.readline()
    except (OSError, KeyboardInterrupt):
        answer = ""
    if answer.strip().lower() != "yes":
        out("review: nothing accepted")
        return 1
    done = accept(top, [k for k, _ in pending])
    out("review: accepted %d finding%s; commits that stage those files are no longer held by them" % (
        len(done), _plural(len(done))))
    return 0


def _reject(top, fp):
    """Move a malformed stamp aside, so nothing reads it as a review."""
    path = stamp_path(top, fp)
    try:
        safefs.inside(top, path)
        os.replace(str(path), str(path) + ".rejected")
    except (safefs.Unsafe, OSError):
        pass


def cli(target, status_only=False, out=print, accept_ids=None, accept_all=False):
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
