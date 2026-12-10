"""Context mapper: an index over a project's .harness/ knowledge, queried per prompt.

The always-loaded files (AGENTS.md, .harness/context.md) only say where knowledge
lives. This module finds which parts of it a prompt needs, the way a database index
finds rows: the knowledge is split into chunk cards (one per bank section, decision
record, feature page, API endpoint, profile or architecture section, generated area
rule), each card carries keywords, the code paths and symbols it mentions and a
token estimate, and a BM25 inverted index over keywords and summaries answers a
query in milliseconds. Cards and index live in .harness/index/ and are rebuilt per
file when a file's content hash changes.

A query picks the best chunks that fit a token budget, skipping chunks already sent
in the session and chunks whose file changed since indexing, and returns pointers
(file#heading plus the first sentence). Only a short chunk with a high score is
inlined. The prompt hook runs in shadow mode until live mode is switched on: it logs
what it would send (ids, scores, tokens; never prompt text) to logs/mapper.jsonl,
and `harness context --eval` scores those logs against what Claude then read.

Every read and write inside a project goes through safefs. Standard library only.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import math
import os
import re
import stat
import time
import uuid
from pathlib import Path

from . import DATA, SHARED, context, decide, memory, outcomes, safefs, session, tokens

VERSION = 2               # 2: underscores kept in names, generic verbs dropped, bank/features/
INDEX = Path(".harness") / "index"
CARDS = INDEX / "cards.json"
TERMS = INDEX / "terms.json"
DEFAULT_BUDGET = 1500
INLINE_MAX_TOKENS = 200
INLINE_MIN_SCORE = 4.0
INLINE_RATIO = 0.75       # inline only near the top score: a weak match is not worth its tokens
MIN_SCORE = 1.5           # one common word shared with a chunk is not a match
RELATIVE_FLOOR = 0.35     # below this share of the best score a chunk is noise for this prompt
MAX_CHUNKS = 6
MAX_FILES = 2000
SOURCE_LIMIT = 2_000_000
INDEX_LIMIT = 50_000_000  # a 2,000-card index is about 1 MB; leave room
TAIL_BYTES = 1_000_000
K1, B = 1.2, 0.75
PROMPT_PATH_BOOST = 3.0
TOUCHED_BOOST = 2.0
SYMBOL_BOOST = 2.0
SPLIT_LEVEL = 3
SYNONYM_WEIGHT = 0.8      # a related word counts, but less than the prompt's own word
LOG_WEIGHT = 0.4          # commit subjects and activity lists echo every task's verbs
LOG_HEADING = re.compile(r"(?i)\b(?:activity|commits?|changelog|task logs?)\b")
# engine/context.py writes this marker into the area rules it generates; rules without it are
# the user's own and load through Claude Code already.
AREA_MARKER = context.RULE_MARK
DEFAULT_KIND_WEIGHTS = {"decision": 1.2, "errors": 1.2, "feature": 1.1, "api": 1.0, "architecture": 1.0,
                        "bank": 1.0, "area": 0.9, "profile": 0.8}
WEIGHTS_KEY = "context_mapper"
KIND_ALIASES = {"decision": "decision", "decisions": "decision", "adr": "decision", "adrs": "decision",
                "error": "errors", "errors": "errors", "pitfalls": "errors", "gotchas": "errors", "feature": "feature",
                "features": "feature", "api": "api", "endpoints": "api", "architecture": "architecture",
                "bank": "bank", "memory": "bank", "area": "area", "areas": "area", "rules": "area",
                "profile": "profile"}
TOUCH_TOOLS = ("Read", "Edit", "Write", "MultiEdit", "NotebookEdit")

STOP = frozenset("""a an and are as at be been but by can could did do does done for from had has have
how if in into is it its just may more most must no not now of on once only or other our out over own
same should so some such than that the their them then there these they this those through to too under
up use used uses using very was we were what when where which while who why will with would you your
also all any each few here about after again against before being below between both during further
off per via etc""".split())
WORD = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
PIECE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")
HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
BACKTICK = re.compile(r"`([^`\n]{1,200})`")
EXT = (r"(?:py|pyi|ts|tsx|js|jsx|mjs|cjs|go|rs|java|kt|kts|rb|php|swift|c|h|cc|cpp|hpp|cs|scala|ex|exs|sql|sh"
       r"|toml|ya?ml|json|css|scss|html|vue|svelte|tf|proto|graphql|md)")
PATH = re.compile(r"(?<![\w/.:@-])((?:[\w.*-]+/)+[\w.*-]*|[\w-]+\.%s)(?![\w/])" % EXT)
HAS_EXT = re.compile(r"\.%s$" % EXT)
IDENT = re.compile(r"^[A-Za-z_][\w.:]*(?:\(\))?$")
CAMEL = re.compile(r"\b(?:[a-z]+[A-Z]|[A-Z][a-z0-9]+[A-Z])\w*\b")
SNAKE = re.compile(r"\b[a-z][a-z0-9]*_[a-z0-9_]+\b")
CALL = re.compile(r"\b([A-Za-z_]\w{2,})\(\)")
# Outside code spans: emphasis marks, and underscores only at the edge of a word, so DB_PATH and
# tests/test_core.py keep theirs.
PLAIN_PART = re.compile(r"\A[A-Za-z0-9._-]{1,64}\Z")
EMPHASIS = re.compile(r"[`*]+|(?<![A-Za-z0-9])_+|_+(?![A-Za-z0-9])")


# --- text --------------------------------------------------------------------

def _stem(w):
    # Crude on purpose: it only has to map "migrations" and "migration" to one term, the same
    # way for the prompt and the cards.
    if len(w) > 5 and w.endswith("ing"):
        return w[:-3]
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 4 and w.endswith("ed"):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        w = w[:-1]
    if len(w) > 4 and w.endswith("e"):
        return w[:-1]
    return w


# Verbs that start almost any task ("add an endpoint", "fix the build"). Matching on them pulls in
# commit subjects and to-do lists instead of the part of the code the task is about.
GENERIC = frozenset(_stem(w) for w in """add adds added adding fix fixes fixed fixing update updates updated
updating make makes made making change changes changed changing new""".split())
SYNONYM_GROUPS = (("endpoint", "route", "api", "handler"), ("test", "spec"), ("db", "database", "model", "schema"))
SYNONYMS = {}
for _group in SYNONYM_GROUPS:
    for _word in _group:
        SYNONYMS.setdefault(_stem(_word), []).extend(_stem(w) for w in _group if w != _word)


def terms(text):
    """Search terms of a text: lowercased words, whole identifiers, and the parts of camelCase and
    snake_case names."""
    out = []
    for word in WORD.findall(text or ""):
        low = word.lower()
        pieces = [p.lower() for part in word.split("_") for p in PIECE.findall(part)]
        for t in ([low] + pieces) if len(pieces) > 1 else [low]:
            if len(t) >= 2 and t not in STOP:
                t = _stem(t)
                if t not in GENERIC:
                    out.append(t)
    return out


def query_terms(prompt):
    """{term: weight} for a prompt: its own terms at 1, and their synonyms at SYNONYM_WEIGHT."""
    weights = dict.fromkeys(terms(prompt), 1.0)
    for t in list(weights):
        for other in SYNONYMS.get(t, ()):
            weights.setdefault(other, SYNONYM_WEIGHT)
    return weights


def _plain(text):
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    parts = re.split(r"`+([^`\n]*)`+", text)
    return "".join(part if i % 2 else EMPHASIS.sub("", part) for i, part in enumerate(parts)).strip()


def _summary(body, fallback):
    """The first sentence of a chunk's prose, at most 160 characters."""
    para, fence = [], False
    for line in body:
        s = line.strip()
        if s.startswith(("```", "~~~")):
            fence = not fence
            if para:
                break
            continue
        if fence or not s or s.startswith(("|", "<!--", "---")) or HEADING.match(s):
            if para:
                break
            continue
        para.append(re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", s))
    text = _plain(" ".join(para))
    m = re.match(r"(.+?[.!?])(?:\s|$)", text)
    text = m.group(1) if m else text
    if len(text) > 160:
        text = text[:157].rstrip() + "..."
    return text or fallback


def _paths_and_symbols(text):
    paths, symbols = [], []

    def add(bucket, value, cap=10):
        if value and value not in bucket and len(bucket) < cap:
            bucket.append(value)

    for inner in BACKTICK.findall(text):
        inner = inner.strip()
        if PATH.fullmatch(inner) and ("/" in inner or HAS_EXT.search(inner)):
            add(paths, inner[2:] if inner.startswith("./") else inner)
        elif IDENT.match(inner) and len(inner) >= 3:
            add(symbols, inner[:-2] if inner.endswith("()") else inner)
    for m in PATH.finditer(text):
        p = m.group(1)
        last = p.rstrip("/").rsplit("/", 1)[-1]
        # "and/or" and "read/write" match the pattern too; keep what looks like a real path.
        if "." in last or "*" in p or p.endswith("/") or p.count("/") >= 2:
            add(paths, p[2:] if p.startswith("./") else p)
    for rx in (CALL, CAMEL, SNAKE):
        for m in rx.finditer(text):
            add(symbols, m.group(1) if rx is CALL else m.group(0))
    return paths, symbols


def _frontmatter(lines):
    """(index of the first line after YAML frontmatter, path globs listed in it)."""
    if not lines or lines[0].strip() != "---":
        return 0, []
    globs = []
    for i in range(1, min(len(lines), 200)):
        s = lines[i].strip()
        if s == "---":
            return i + 1, globs
        m = re.match(r"^-\s*[\"']?([^\"']+?)[\"']?\s*$", s)
        if m:
            globs.append(m.group(1))
    return 0, []


def _sections(lines, start, level):
    """(heading or None, first line, end line) for each part split at headings up to level."""
    out, fence = [], False
    head, first = None, start
    for i in range(start, len(lines)):
        s = lines[i]
        if s.lstrip().startswith(("```", "~~~")):
            fence = not fence
            continue
        m = None if fence else HEADING.match(s)
        if m and len(m.group(1)) <= level:
            out.append((head, first, i))
            head, first = _plain(m.group(2)), i
    out.append((head, first, len(lines)))
    return out


# --- sources -----------------------------------------------------------------

def kind_of(rel):
    """The chunk kind for a project-relative path, or None when the mapper does not index it."""
    parts = rel.split("/")
    name = parts[-1].lower()
    if not name.endswith(".md") or name.startswith("."):
        return None
    # File and folder names are printed in the prompt note and by `harness context`.
    if not memory.PLAIN_FILE.match(parts[-1]) or not all(PLAIN_PART.match(p) for p in parts[:-1]):
        return None
    if rel == ".harness/profile.md":
        return "profile"
    if rel == ".harness/decisions.md":
        return "decision"
    if parts[:2] == [".harness", "architecture"]:
        return "architecture"
    if parts[:2] == [".harness", "api"]:
        return "api"
    # fieldbook writes feature pages to bank/features/; .harness/memory/features/ is the older place.
    if parts[:3] == [".harness", "memory", "features"] or parts[:4] == [".harness", "memory", "bank", "features"] \
            or parts[:3] == [".fieldbook", "bank", "features"]:
        return "feature"
    bank = (parts[:3] == [".harness", "memory", "bank"] and len(parts) == 4) \
        or (parts[:2] == [".harness", "memory"] and len(parts) == 3 and name != "memory-index.md") \
        or (parts[:2] == [".fieldbook", "bank"] and len(parts) == 3)
    if bank:
        if "decision" in name:
            return "decision"
        if "error" in name or "pitfall" in name or "gotcha" in name:
            return "errors"
        return "bank"
    if parts[:2] == [".claude", "rules"] and len(parts) == 3:
        return "area"
    return None


def _listing(root, rel, depth):
    """Markdown files under a project folder, sorted. Symlinks are never followed."""
    if not safefs.is_dir(root, root / rel):
        return []
    try:
        folder = safefs.inside(root, root / rel)
        entries = sorted(os.scandir(folder), key=lambda e: e.name)
    except (safefs.Unsafe, OSError):
        return []
    out = []
    for e in entries:
        if e.name.startswith("."):
            continue
        try:
            if e.is_file(follow_symlinks=False) and e.name.endswith(".md"):
                out.append("%s/%s" % (rel, e.name))
            elif depth > 1 and e.is_dir(follow_symlinks=False):
                out.extend(_listing(root, "%s/%s" % (rel, e.name), depth - 1))
        except OSError:
            continue
    return out


def sources(root):
    """Project-relative paths of every file the mapper indexes, with their kind."""
    root = Path(root)
    found = [".harness/profile.md", ".harness/decisions.md"]
    for rel, depth in ((".harness/memory", 1), (".harness/memory/bank", 1), (".fieldbook/bank", 1),
                       (".claude/rules", 1), (".harness/architecture", 3), (".harness/api", 3),
                       (".harness/memory/features", 3), (".harness/memory/bank/features", 3),
                       (".fieldbook/bank/features", 3)):
        found.extend(_listing(root, rel, depth))
    out, seen = [], set()
    for rel in found:
        kind = kind_of(rel)
        if kind and rel not in seen and len(out) < MAX_FILES:
            seen.add(rel)
            out.append((rel, kind))
    return out


def _stat(root, rel):
    """(mtime_ns, size) of a regular file under root, or None."""
    try:
        st = os.lstat(safefs.inside(root, Path(root) / rel))
    except (safefs.Unsafe, OSError):
        return None
    return (st.st_mtime_ns, st.st_size) if stat.S_ISREG(st.st_mode) else None


# --- build -------------------------------------------------------------------

def _card_id(rel, heading, n):
    return hashlib.sha1(("%s\0%s\0%d" % (rel, heading, n)).encode("utf-8")).hexdigest()[:12]


def chunk(rel, kind, text):
    """Cards for one file. Feature pages and area rules are one card; the rest split at headings."""
    lines = text.splitlines()
    start, globs = _frontmatter(lines)
    title = Path(rel).stem
    parts = [(None, start, len(lines))] if kind in ("feature", "area") else _sections(lines, start, SPLIT_LEVEL)
    cards, seen = [], {}
    for head, first, end in parts:
        body = lines[first + 1:end] if head is not None else lines[first:end]
        if not any(s.strip() for s in body):
            continue
        if head is None:
            found = next((_plain(m.group(2)) for m in map(HEADING.match, body) if m), None)
            head = found or title
        section = "\n".join(lines[first:end])
        paths, symbols = _paths_and_symbols(section)
        if kind == "area":
            paths = (globs + [p for p in paths if p not in globs])[:10]
        summary = _summary(body, head)
        counts = {}
        for t in terms(head) * 3 + terms(section) + terms(" ".join(paths + symbols + [title])):
            counts[t] = counts.get(t, 0) + 1
        keywords = [t for t, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:16]]
        n = seen.get(head, 0)
        seen[head] = n + 1
        cards.append({"id": _card_id(rel, head, n), "kind": kind, "file": rel, "heading": head,
                      "line": first + 1, "end": end, "summary": summary, "keywords": keywords,
                      "paths": paths, "symbols": symbols, "tokens": tokens(section)})
    return cards


def _read_json(root, rel):
    data = safefs.read_bytes(root, Path(root) / rel, INDEX_LIMIT)
    if data is None:
        return None
    try:
        out = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    return out if isinstance(out, dict) else None


def _inverted(cards):
    """BM25 postings over each card's keywords, heading and summary, plus path and symbol lookups.

    Each list of card numbers is stored as one space-separated string ("12 40:3" is card 12 once,
    card 40 three times): JSON parses a few thousand strings much faster than tens of thousands of
    small arrays, and a query decodes only the entries its words hit."""
    postings, dl = {}, []
    by_base, prefixes, symbols = {}, {}, {}
    for i, c in enumerate(cards):
        doc = list(c["keywords"]) + terms(c["heading"]) + terms(c["summary"])
        dl.append(len(doc))
        counts = {}
        for t in doc:
            counts[t] = counts.get(t, 0) + 1
        for t, tf in counts.items():
            postings.setdefault(t, []).append(str(i) if tf == 1 else "%d:%d" % (i, tf))
        for p in c["paths"]:
            last = p.rstrip("/").rsplit("/", 1)[-1]
            if "*" in p or p.endswith("/") or "." not in last:
                prefixes.setdefault(p, []).append(i)
            else:
                by_base.setdefault(last.lower(), {}).setdefault(p, []).append(i)
        for s in c["symbols"]:
            symbols.setdefault(s.lower(), []).append(i)
    return {"n": len(cards), "avgdl": (sum(dl) / len(dl)) if dl else 0.0, "dl": dl,
            "postings": {t: " ".join(v) for t, v in postings.items()},
            "by_base": {b: {p: _joined(v) for p, v in paths.items()} for b, paths in by_base.items()},
            "prefixes": {p: _joined(v) for p, v in prefixes.items()},
            "symbols": {s: _joined(v) for s, v in symbols.items()}}


def _joined(numbers):
    return " ".join(str(i) for i in numbers)


def _numbers(text):
    return [int(x) for x in text.split()]


CARD_FIELDS = {"id": str, "kind": str, "file": str, "heading": str, "line": int, "end": int, "summary": str,
               "keywords": list, "paths": list, "symbols": list, "tokens": int}


def _valid(card):
    return isinstance(card, dict) and all(isinstance(card.get(k), t) for k, t in CARD_FIELDS.items())


def build(root):
    """Bring .harness/index/ up to date. Files whose size and mtime are unchanged keep their
    cards without a read; a changed file is hashed and re-chunked only when its content differs.
    Returns counts and timing; built is False when the project has no .harness/ folder or the
    index could not be written."""
    return _build(root)[0]


def _build(root):
    """(build stats, the index as load() returns it, or None)."""
    started = time.perf_counter()
    root = Path(root)
    if not safefs.is_dir(root, root / ".harness"):
        return {"built": False, "why": "no .harness folder"}, None
    old = _read_json(root, CARDS) or {}
    if old.get("version") != VERSION or not isinstance(old.get("files"), dict) or not isinstance(old.get("cards"), list):
        old = {"files": {}, "cards": []}
    old_cards, damaged = {}, set()
    for c in old["cards"]:
        if _valid(c):
            old_cards.setdefault(c["file"], []).append(c)
        elif isinstance(c, dict) and isinstance(c.get("file"), str):
            damaged.add(c["file"])
    files, cards, reindexed, changed = {}, [], 0, False
    for rel, kind in sources(root):
        st = _stat(root, rel)
        if st is None:
            continue
        prev = old["files"].get(rel)
        prev = prev if isinstance(prev, dict) and prev.get("kind") == kind and rel not in damaged else None
        if prev and [prev.get("mtime"), prev.get("size")] == list(st):
            files[rel] = prev
            cards.extend(old_cards.get(rel, []))
            continue
        data = safefs.read_bytes(root, root / rel, SOURCE_LIMIT)
        if data is None:
            continue
        digest = hashlib.sha256(data).hexdigest()
        changed = True
        files[rel] = {"kind": kind, "mtime": st[0], "size": st[1], "sha256": digest}
        if prev and prev.get("sha256") == digest:
            cards.extend(old_cards.get(rel, []))
            continue
        reindexed += 1
        text = data.decode("utf-8", "replace")
        if kind != "area" or AREA_MARKER in text:
            cards.extend(chunk(rel, kind, text))
    removed = len(set(old["files"]) - set(files))
    changed = changed or bool(removed)
    if not changed and old.get("stamp"):
        inverted = _read_json(root, TERMS)
        if inverted and inverted.get("stamp") == old["stamp"]:
            return {"built": True, "written": False, "files": len(files), "cards": len(cards), "reindexed": 0,
                    "removed": 0, "ms": round((time.perf_counter() - started) * 1000, 1)}, (old, inverted)
    # A fresh stamp per write: the two files are replaced one after the other, and a reader that
    # catches one new and one old must see that they do not belong together.
    stamp = uuid.uuid4().hex[:16]
    inverted = dict(_inverted(cards), version=VERSION, stamp=stamp)
    doc = {"version": VERSION, "stamp": stamp, "built": int(time.time()), "files": files, "cards": cards}
    try:
        # The index is derived from files already in the project; keep it out of git everywhere.
        if not safefs.is_regular(root, root / INDEX / ".gitignore"):
            safefs.write_text(root, root / INDEX / ".gitignore", "*\n")
        safefs.write_text(root, root / TERMS, json.dumps(inverted, separators=(",", ":")))
        safefs.write_text(root, root / CARDS, json.dumps(doc, separators=(",", ":")))
    except (safefs.Unsafe, OSError) as exc:
        return {"built": False, "why": "could not write the index: %s" % exc}, None
    return {"built": True, "written": True, "files": len(files), "cards": len(cards), "reindexed": reindexed,
            "removed": removed, "ms": round((time.perf_counter() - started) * 1000, 1)}, (doc, inverted)


def load(root):
    """(cards document, inverted index) when both exist and belong together, else None."""
    cards = _read_json(root, CARDS)
    inverted = _read_json(root, TERMS)
    if not cards or not inverted or cards.get("version") != VERSION or not cards.get("stamp") \
            or cards.get("stamp") != inverted.get("stamp") or not isinstance(cards.get("cards"), list):
        return None
    return cards, inverted


# --- query -------------------------------------------------------------------

def kind_weights():
    """Per-kind weights: defaults, overridden by numeric values under context_mapper in the
    decision engine's learned weights file."""
    weights = dict(DEFAULT_KIND_WEIGHTS)
    learned = decide._load(DATA / "weights.json", {}).get(WEIGHTS_KEY)
    if isinstance(learned, dict) and isinstance(learned.get("weights"), dict):
        for k, v in learned["weights"].items():
            if k in weights and isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
                weights[k] = float(v)
    return weights


def _path_match(p, q):
    """Whether a path a card mentions (file, folder or glob) covers the path q."""
    if p == q:
        return True
    if "*" in p and fnmatch.fnmatchcase(q, p):
        return True
    base = p.split("*", 1)[0].rstrip("/")
    if base and ("*" in p or p.endswith("/") or "." not in base.rsplit("/", 1)[-1]):
        return q == base or q.startswith(base + "/") or ("/" + base + "/") in q
    return q.endswith("/" + p) or p.endswith("/" + q)


def _relative(path, root):
    path = str(path)
    if root is not None:
        prefix = str(root).rstrip("/") + "/"
        if path.startswith(prefix):
            return path[len(prefix):]
    return path[2:] if path.startswith("./") else path


def _boosts(inverted, prompt, touched):
    boost = {}

    def add(idxs, amount, seen):
        for i in idxs:
            if (i, amount) not in seen:
                seen.add((i, amount))
                boost[i] = boost.get(i, 0.0) + amount

    by_base, prefixes = inverted.get("by_base", {}), inverted.get("prefixes", {})
    for targets, amount in (([m.group(1) for m in PATH.finditer(prompt)], PROMPT_PATH_BOOST), (touched, TOUCHED_BOOST)):
        seen = set()
        for q in targets:
            q = q[2:] if q.startswith("./") else q
            for p, idxs in by_base.get(q.rstrip("/").rsplit("/", 1)[-1].lower(), {}).items():
                if _path_match(p, q):
                    add(_numbers(idxs), amount, seen)
            for p, idxs in prefixes.items():
                if _path_match(p, q):
                    add(_numbers(idxs), amount, seen)
    seen = set()
    symbols = inverted.get("symbols", {})
    for word in set(re.findall(r"[A-Za-z_][\w.:]*", prompt)):
        word = word.rstrip(".:").lower()
        if len(word) >= 3 and word in symbols and word not in STOP and _stem(word) not in GENERIC:
            add(_numbers(symbols[word]), SYMBOL_BOOST, seen)
    return boost


def score(index, prompt, touched=()):
    """{card index: score} for every card that matches the prompt or the touched files at all."""
    doc, inverted = index
    n, avgdl, dl = inverted.get("n", 0), inverted.get("avgdl") or 1.0, inverted.get("dl", [])
    postings = inverted.get("postings", {})
    scores = {}
    for t, weight in query_terms(prompt).items():
        post = postings.get(t, "").split()
        if not post:
            continue
        idf = math.log(1 + (n - len(post) + 0.5) / (len(post) + 0.5))
        for entry in post:
            i, _, tf = entry.partition(":")
            i, tf = int(i), int(tf or 1)
            scores[i] = scores.get(i, 0.0) + weight * idf * tf * (K1 + 1) / (tf + K1 * (1 - B + B * dl[i] / avgdl))
    for i, extra in _boosts(inverted, prompt, list(touched)).items():
        scores[i] = scores.get(i, 0.0) + extra
    weights = kind_weights()
    cards = doc["cards"]

    def factor(card):
        log = LOG_HEADING.search(card.get("heading") or "")
        return weights.get(card.get("kind"), 1.0) * (LOG_WEIGHT if log else 1.0)

    return {i: s * factor(cards[i]) for i, s in scores.items() if 0 <= i < len(cards)}


def _section_text(root, card, meta):
    """The chunk's text, read now, or None when the file no longer matches what was indexed."""
    data = safefs.read_bytes(root, Path(root) / card["file"], SOURCE_LIMIT)
    if data is None or hashlib.sha256(data).hexdigest() != meta.get("sha256"):
        return None
    lines = data.decode("utf-8", "replace").splitlines()
    return "\n".join(lines[card["line"] - 1:card["end"]]).strip()


def _empty(budget_tokens, cards):
    return {"chunks": [], "budget": budget_tokens, "used": 0, "cards": cards, "skipped_sent": 0,
            "skipped_stale": 0, "ms": 0.0}


def query(root, prompt, touched_paths=(), budget_tokens=DEFAULT_BUDGET, session_id=None, index=None):
    """The chunks to send for a prompt, best first, within budget_tokens of chunk text.

    Chunks already sent in this session and chunks whose file changed since the index was built
    are skipped. With a session id the chosen ids are recorded in the engine's session state, so
    the next prompt does not send them again.
    """
    started = time.perf_counter()
    root = Path(root)
    result = _empty(budget_tokens, 0)
    index = index or load(root)
    if index is None or not prompt:
        result["ms"] = round((time.perf_counter() - started) * 1000, 2)
        return result
    doc = index[0]
    cards, files = doc["cards"], doc.get("files", {})
    result["cards"] = len(cards)
    touched = [_relative(p, root) for p in touched_paths]
    scores = score(index, prompt, touched)
    ranked = sorted((i for i, s in scores.items() if s >= MIN_SCORE), key=lambda i: (-scores[i], i))
    best = scores[ranked[0]] if ranked else 0.0
    stat_cache = {}
    with session.update(session_id) as state:
        sent = set(state.get("mapper_sent", []))
        for i in ranked:
            s = scores[i]
            if len(result["chunks"]) >= MAX_CHUNKS or s < best * RELATIVE_FLOOR:
                break
            c = cards[i]
            if c["id"] in sent:
                result["skipped_sent"] += 1
                continue
            if c["tokens"] > budget_tokens - result["used"]:
                continue
            meta = files.get(c["file"], {})
            if c["file"] not in stat_cache:
                stat_cache[c["file"]] = _stat(root, c["file"])
            if stat_cache[c["file"]] is None or list(stat_cache[c["file"]]) != [meta.get("mtime"), meta.get("size")]:
                result["skipped_stale"] += 1
                continue
            inline = None
            if c["tokens"] < INLINE_MAX_TOKENS and s >= max(INLINE_MIN_SCORE, best * INLINE_RATIO):
                inline = _section_text(root, c, meta)
                if inline is None:
                    result["skipped_stale"] += 1
                    continue
            result["chunks"].append({"id": c["id"], "kind": c["kind"], "file": c["file"], "heading": c["heading"],
                                     "summary": c["summary"], "tokens": c["tokens"], "score": round(s, 3),
                                     "inline": inline})
            result["used"] += c["tokens"]
        if session_id and result["chunks"]:
            state["mapper_sent"] = sorted(sent | {c["id"] for c in result["chunks"]})
    result["ms"] = round((time.perf_counter() - started) * 1000, 2)
    return result


def focus(root, text, budget_tokens=DEFAULT_BUDGET):
    """Focused mode: every card of a kind ("decisions", "api") or of one generated area rule,
    in file order; anything else is a query with no session."""
    index = load(root)
    if index is None:
        return _empty(budget_tokens, 0)
    cards = index[0]["cards"]
    key = text.strip().lower()
    kind = KIND_ALIASES.get(key)
    area = [c for c in cards if c["kind"] == "area" and Path(c["file"]).stem.lower() == key]
    if not kind and not area:
        return query(root, text, budget_tokens=budget_tokens, index=index)
    picked = [c for c in cards if c["kind"] == kind] + [c for c in area if c["kind"] != kind]
    if area:
        globs = [p for c in area for p in c["paths"]]
        picked += [c for c in cards if c not in picked and any(_path_match(g, p) for g in globs for p in c["paths"])]
    result = _empty(budget_tokens, len(cards))
    for c in picked:
        if c["tokens"] > budget_tokens - result["used"]:
            continue
        result["chunks"].append({"id": c["id"], "kind": c["kind"], "file": c["file"], "heading": c["heading"],
                                 "summary": c["summary"], "tokens": c["tokens"], "score": None, "inline": None})
        result["used"] += c["tokens"]
    return result


def render(result):
    """The note for Claude: one pointer line per chunk, inline text for the few that earn it."""
    if not result.get("chunks"):
        return ""
    lines = ["Project knowledge for this prompt, from .harness/ (file#section, size in tokens). "
             "Read a section before relying on it; an indented block below a line is the whole section:"]
    # Headings, summaries and sections are repository text: each line is cleaned (no control,
    # format, private-use or unassigned characters) before it reaches Claude's context.
    for c in result["chunks"]:
        routes = c["heading"].strip().lower() == "http routes"
        summary = "routes scanned from the code" if routes else memory.clean(c["summary"], 400)
        lines.append("- %s#%s (%d tok): %s" % (memory.clean(c["file"]), memory.clean(c["heading"], 80), c["tokens"], summary))
        for x in (c.get("inline") or "").splitlines():
            x = memory.clean(x, 400)
            if routes and x.startswith(("- ", "* ")):
                # The same rule as the area rules: a route line is one route or it is left out.
                fact = context.route_fact(x[2:])
                if not fact:
                    continue
                x = "- " + fact
            lines.append("    " + x if x else "")
    return "\n".join(lines)


def render_full(root):
    """Full mode: every card with its size, grouped by file."""
    index = load(root)
    if index is None:
        return ""
    cards = index[0]["cards"]
    lines, total = [], 0
    for c in sorted(cards, key=lambda c: (c["file"], c["line"])):
        lines.append("%6d tok  %s#%s  %s" % (c["tokens"], memory.clean(c["file"]), memory.clean(c["heading"]),
                                             memory.clean(c["summary"], 400)))
        total += c["tokens"]
    files = len({c["file"] for c in cards})
    lines.append("%6d tok  total: %d sections in %d files" % (total, len(cards), files))
    return "\n".join(lines)


# --- the prompt hook -----------------------------------------------------------

def touched(transcript, root=None, limit=10):
    """Files the main conversation read or edited most recently, newest first, relative to root
    when under it. Only the transcript's tail is read."""
    if not isinstance(transcript, str) or not transcript:
        return []
    try:
        fd = os.open(transcript, os.O_RDONLY | os.O_NONBLOCK)      # a FIFO must not hang the prompt hook
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return []
        with os.fdopen(fd, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - TAIL_BYTES))
            data = fh.read(TAIL_BYTES)
    except OSError:
        return []
    lines = data.split(b"\n")
    if size > TAIL_BYTES:
        lines = lines[1:]
    out = []
    for raw in reversed(lines):
        try:
            entry = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            continue
        msg = entry.get("message") if isinstance(entry, dict) else None
        if not isinstance(msg, dict) or entry.get("isSidechain") or not isinstance(msg.get("content"), list):
            continue
        for block in reversed(msg["content"]):
            if not isinstance(block, dict) or block.get("type") != "tool_use" or block.get("name") not in TOUCH_TOOLS:
                continue
            inp = block.get("input") if isinstance(block.get("input"), dict) else {}
            path = inp.get("file_path") or inp.get("notebook_path")
            if isinstance(path, str) and path:
                rel = _relative(path, root)
                if rel not in out:
                    out.append(rel)
                if len(out) >= limit:
                    return out
    return out


def live(root, use_config=True):
    """Live mode: "mapper": "live" in .harness/config.json, else the ~/.ai-rules/mapper.live
    flag. A project's "mapper": "shadow" keeps it in shadow mode under the global flag."""
    if use_config:
        text = safefs.read_text(root, Path(root) / ".harness" / "config.json", 65536)
        try:
            cfg = json.loads(text) if text else {}
        except (ValueError, RecursionError):
            cfg = {}
        value = cfg.get("mapper") if isinstance(cfg, dict) else None
        if value in ("live", "shadow"):
            return value == "live"
    return (SHARED / "mapper.live").exists()


def log(result, session_id, transcript, mode, project_name=None):
    """One line in logs/mapper.jsonl: what was (or would have been) sent. Never prompt text."""
    record = {"id": uuid.uuid4().hex[:12], "ts": int(time.time()), "mode": mode, "session": session_id,
              "transcript": transcript, "project": project_name, "cards": result.get("cards", 0),
              "budget": result.get("budget"), "used": result.get("used", 0), "ms": result.get("ms"),
              "skipped_sent": result.get("skipped_sent", 0), "skipped_stale": result.get("skipped_stale", 0),
              "chunks": [{"id": c["id"], "file": c["file"], "kind": c["kind"], "score": c["score"],
                          "tokens": c["tokens"], "inline": bool(c.get("inline"))} for c in result.get("chunks", [])]}
    decide._append("mapper", record)
    return record


def auto(root, prompt, session_id, transcript=None, use_config=True):
    """The prompt hook's entry point: refresh the index, choose chunks, log them, and return the
    note to inject in live mode, else None. In shadow mode the chosen chunks still count as sent
    for the session, so the log shows what live mode would have done."""
    root = Path(root)
    stats, index = _build(root)
    if not stats.get("built") or index is None:
        return None
    mode = "live" if live(root, use_config) else "shadow"
    result = query(root, prompt, touched(transcript, root), session_id=session_id, index=index)
    log(result, session_id, transcript, mode, root.name)
    return render(result) if mode == "live" and result["chunks"] else None


# --- outcomes and evaluation ---------------------------------------------------

def _knowledge(path):
    """The project-relative path of a file the mapper could index, from an absolute path, or None."""
    path = str(path)
    for marker in ("/.harness/", "/.claude/rules/", "/.fieldbook/bank/"):
        at = path.rfind(marker)
        if at >= 0:
            rel = path[at + 1:]
            return rel if kind_of(rel) else None
    return None


def _pointer_named(decisions, rec):
    """Memory files the existing pointer note showed for the same prompt, matched by session and time."""
    for d in decisions:
        ctx = d.get("ctx") if isinstance(d.get("ctx"), dict) else {}
        if ctx.get("session") == rec.get("session") and abs(d.get("ts", 0) - rec.get("ts", 0)) <= 5:
            names = ctx.get("names") if isinstance(ctx.get("names"), dict) else {}
            return [n for n in names.get("memory", []) if isinstance(n, str)]
    return []


def label():
    """Match mapper log records to what Claude read in the turn that answered the prompt.

    A chunk is used when Claude Read its file in that turn. Records are labelled once, after
    the turn is complete, with the same transcript parsing as the decision outcomes. Returns
    the number labelled."""
    with decide._flock("mapper-label"):
        done = {r["id"] for r in decide.read_log("mapper-outcomes")}
        pointers = [d for d in decide.read_log("decisions") if d.get("q") == "pointer_useful" and d.get("answer") is True]
        cache, count, now = {}, 0, time.time()
        for rec in decide.read_log("mapper"):
            path = rec.get("transcript")
            if rec["id"] in done or not isinstance(path, str) or now - rec.get("ts", 0) > outcomes.MAX_AGE_SECONDS:
                continue
            if path not in cache:
                cache[path] = outcomes._entries(path)
            entries = cache[path]
            if not entries:
                continue
            turn, _, complete = outcomes._turns(entries, rec.get("ts", 0))
            if turn is None or not complete or not any(outcomes._is_reply(o) for o in turn):
                continue
            read = sorted({k for tool, inp in outcomes._uses(turn) if tool == "Read"
                           for k in [_knowledge(inp.get("file_path", ""))] if k})
            chunks = rec.get("chunks") if isinstance(rec.get("chunks"), list) else []
            named = _pointer_named(pointers, rec)
            decide._append("mapper-outcomes", {
                "id": rec["id"], "ts": int(now), "read": read,
                "used": [c.get("id") for c in chunks if isinstance(c, dict) and c.get("file") in read],
                "pointer": named,
                "pointer_used": [n for n in named if any(r.endswith("/bank/" + n) for r in read)],
            })
            done.add(rec["id"])
            count += 1
        return count


def _ratio(a, b):
    return round(a / b, 3) if b else None


def _f1(p, r):
    if p is None or r is None:
        return None
    return round(2 * p * r / (p + r), 3) if p + r else 0.0


def evaluate():
    """Label what can be labelled, then report precision and recall of the mapper's (would-)send
    against the files Claude actually read, next to the same figures for the pointer note."""
    labelled = label()
    found = {}
    for r in decide.read_log("mapper-outcomes"):
        found.setdefault(r["id"], r)
    records = decide.read_log("mapper")
    sent_chunks = used_chunks = sent_files = hit_files = reads = 0
    named = named_used = pointer_hit_files = 0
    modes = {}
    rows = 0
    for rec in records:
        modes[rec.get("mode", "?")] = modes.get(rec.get("mode", "?"), 0) + 1
        out = found.get(rec["id"])
        if out is None:
            continue
        rows += 1
        chunks = [c for c in rec.get("chunks", []) if isinstance(c, dict)]
        files = {c.get("file") for c in chunks}
        read = set(out.get("read", []))
        sent_chunks += len(chunks)
        used_chunks += len(out.get("used", []))
        sent_files += len(files)
        hit_files += len(read & files)
        reads += len(read)
        pointer = out.get("pointer", [])
        named += len(pointer)
        named_used += len(out.get("pointer_used", []))
        pointer_hit_files += sum(1 for r in read if any(r.endswith("/bank/" + n) for n in pointer))
    mapper = {"chunks_sent": sent_chunks, "chunks_used": used_chunks,
              "chunk_precision": _ratio(used_chunks, sent_chunks),
              "file_precision": _ratio(hit_files, sent_files), "recall": _ratio(hit_files, reads)}
    mapper["f1"] = _f1(mapper["file_precision"], mapper["recall"])
    pointer = {"files_named": named, "files_used": named_used, "file_precision": _ratio(named_used, named),
               "recall": _ratio(pointer_hit_files, reads)}
    pointer["f1"] = _f1(pointer["file_precision"] if named else 0.0, pointer["recall"])
    beats = None if mapper["f1"] is None or pointer["f1"] is None else mapper["f1"] > pointer["f1"]
    return {"records": len(records), "modes": modes, "labelled_now": labelled, "labelled": rows,
            "knowledge_files_read": reads, "mapper": mapper, "pointer_note": pointer, "beats_pointer": beats}
