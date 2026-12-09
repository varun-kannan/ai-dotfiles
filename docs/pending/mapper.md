# Pending: context mapper

Text and integration steps for files this job does not own. Merge by hand.

New files from this job: `engine/mapper.py`, `commands/context.md` (installed by the existing
`commands/*.md` glob), `tests/test_mapper.py`. Changed: a `context` subcommand in `bin/harness`
and one function plus its call site (`context_map`) in `agents/claude-code/hooks/prompt-route.py`.

## 1. docs/ENGINE.md: new section after the decision engine section

```markdown
## Context mapper

The always-loaded files say where project knowledge lives. The context mapper finds which parts
of it a prompt needs, the way a database index finds rows.

`engine/mapper.py` splits a project's knowledge into chunk cards: each section (by heading, up to
`###`) of `.harness/profile.md`, the bank files in `.harness/memory/bank/` (and `.fieldbook/bank/`
until it moves), `.harness/architecture/` and `.harness/api/`; each decision record in a bank
file whose name contains "decision" or in `.harness/decisions.md`; each feature page in
`.harness/memory/features/` as one card; and each generated area rule in `.claude/rules/` (only
files carrying the generated marker; your own rules load through Claude Code already).
`.harness/context.md` and `memory-index.md` are left out because they load anyway.

A card holds an id, the file and heading, the first sentence as a summary, up to 16 keywords,
the code paths and symbol names the section mentions, a token estimate (chars/4) and the line
range. Cards go to `.harness/index/cards.json` with each file's size, mtime and SHA-256, and a
BM25 inverted index over keywords, heading and summary goes to `.harness/index/terms.json`.
`.harness/index/.gitignore` keeps both out of git. A rebuild re-reads only files whose size or
mtime changed and re-chunks only those whose hash changed. Symlinks anywhere below the project
are refused: every read and write goes through `engine/safefs.py`.

A query scores each card as BM25 over the prompt's words, plus a boost when the prompt names a
path or symbol the card mentions, plus a smaller boost when a file Claude read or edited recently
in the session falls under a path the card mentions (area rule globs included). The sum is
multiplied by a per-kind weight: decision and errors 1.2, feature 1.1, api, architecture and bank
1.0, area 0.9, profile 0.8. Numeric values under `context_mapper.weights` in
`~/.ai-rules/data/weights.json` override these. It then takes the best chunks, at most six, until
1,500 tokens of chunk text are used, skipping chunks under 1.5 or under 35% of the best score,
chunks already sent in the session (kept in the engine's per-session state) and chunks whose file
changed since indexing. Each chunk is a pointer, `file#heading` plus its summary; a chunk under
200 tokens that scores near the top is inlined.

Measured on a 2,000-card index: a query takes about 20 ms, a no-change rebuild check about 15 ms,
and a full build about 1 s. A typical bank (about 140 cards) builds in under 100 ms.

### Shadow mode first

On each prompt the UserPromptSubmit hook refreshes the index and runs a query, under the same
gate as the memory pointer: the project must have been set up by the engine and be yours (a
trusted repo, or a folder the engine saw empty first). It logs what it would send to
`~/.ai-rules/logs/mapper.jsonl`: chunk ids, files, kinds, scores, tokens, session id and
transcript path. Prompt text is never logged. Nothing is injected until live mode is on:

- `"mapper": "live"` in the project's `.harness/config.json`, or
- the flag file `~/.ai-rules/mapper.live` for every project; a project's `"mapper": "shadow"`
  keeps it in shadow mode under the flag.

In shadow mode the chunks it would send still count as sent for the session, so the log shows
what live mode would have done.

### Is it working

`harness context --eval` labels each logged prompt from the Claude Code transcript, with the
same turn parsing as the decision outcomes: a chunk is used when Claude Read its file in the turn
that answered the prompt. Labels go to `~/.ai-rules/logs/mapper-outcomes.jsonl`, once per prompt,
after the turn is complete. The report gives chunk and file precision and recall of the mapper's
(would-)send against the knowledge files Claude read, the same figures for the memory files the
pointer note named for the same prompt, and `beats_pointer` (higher F1 than the pointer note).

### Commands

| Command | Does |
|---|---|
| `harness context QUERY` | the sections a query points to, ranked, within `--budget` tokens (default 1,500) |
| `harness context AREA` | every section of a kind (`decisions`, `api`, `architecture`, `features`, `errors`, `profile`, `bank`) or of a generated area rule, plus sections that mention a path under that rule's globs |
| `harness context --full` | every indexed section with its size and the total |
| `harness context --build` | rebuild the index now and print what changed |
| `harness context --eval` | the report above |
| `/context <area or query>` | Claude runs the focused form and reads what it points to |
| `/context full` | Claude runs `--full` and reads the listed files |

All forms take `--cwd DIR`; the default is the current folder. Every form but `--eval` builds
the index first, so it exits 3 while the engine is off or the project is excluded.
```

## 2. docs/ENGINE.md: the prompt hook row or paragraph

Where the prompt hook's outputs are described, add:

```markdown
It also runs the context mapper (see Context mapper). In shadow mode, the default, that only
writes a log line; in live mode it adds a list of `.harness/` sections to the same
additionalContext note.
```

## 3. README.md: commands list

Add to the `harness` command list:

```markdown
- `harness context QUERY|AREA|--full|--eval`: the `.harness/` sections a prompt or area needs, from a local index (shadow mode until switched on)
```

and to the slash command list:

```markdown
- `/context <area or query> | full`: find and read the project notes for an area or query, or all of them
```

## 4. docs/COMMAND-REFERENCE.md (not owned by this job)

```markdown
### /context

`/context <area or query>` runs `harness context` for that area or query and reads the
sections it points to. `/context full` lists every indexed section with its size and reads the
files.
```

## 5. Integration steps for other owners

- `engine/generate.py`: after it regenerates a project's `.harness/` files, call
  `mapper.build(root)` so the index is current before the next prompt. The prompt hook already
  rebuilds incrementally on each prompt, so this only saves the first prompt's re-read.
- `engine/generate.py` `remove()`: delete `.harness/index/cards.json`, `terms.json` and
  `.gitignore`, then the folder, before it removes `.harness/`; otherwise `safefs.rmdir` on
  `.harness` fails once an index exists.
- `config/decisions.json`: `decide.learn()` rewrites `~/.ai-rules/data/weights.json` keeping only
  questions defined in config with `"learn": true`, so a `context_mapper` entry placed there by
  hand is dropped on the next `harness learn`. Learning the per-kind weights needs either a
  config entry that `learn()` leaves alone or a separate weights file; nothing fits them yet.
- `agents/claude-code/hooks/prompt-route.py` docstring: mention the mapper next to the two
  suggestions (left out here to keep this job's change to one function and its call site).
