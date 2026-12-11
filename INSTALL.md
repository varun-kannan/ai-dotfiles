# Install
<!-- hygiene:ignore-file - contains verification fixtures that quote the scanned patterns -->

Universal rules, enforcement tooling and skills for every AI agent on this
machine.

```bash
./install.sh
./install.sh --existing-repos ~/Documents
```

Idempotent. Edit anything here and re-run. Claude Code, Codex, Cursor, Hermes, Gemini CLI
and OpenCode are configured only when their folder exists. The ChatGPT and Claude apps get
no file, only the paste step. The installer runs programs only from fixed system folders
(`/usr/bin`, `/bin`, `/usr/sbin`, `/sbin`, `/usr/local/bin`, `/opt/homebrew/bin`), so a
program in this checkout, a virtualenv or a direnv folder is not picked up; it uses your
own PATH only to record where `git` and `claude` are. If
an agent or a step cannot be completed (a rules file, the git template hooks, `git
config`, a repo under `--existing-repos`), the rest is still installed and the
installer exits 1 naming what failed. The exception is the shared release: when it cannot be
copied or switched over, the installer says so ("nothing was installed" or "partly
installed") and stops before the agents and hooks. Exit 2 is a usage error. `./install.sh --help` prints the usage; an unknown
argument is an error, not an install.

---

## Architecture

One source of truth, four delivery layers, each covering a failure of the one
above it.

```
rules/RULES.md  (source of truth)
    |
    +-- ~/.ai-rules/RULES.md          canonical copy + shared tooling
    +-- ~/.claude/CLAUDE.md           Claude Code reads this
    +-- ~/.codex/AGENTS.md            Codex reads this
    +-- rules/paste-into-chat-ui.txt  for app UIs with no config file
```

| Layer | Mechanism | Scope | Reliability |
|---|---|---|---|
| 1 | Rules files | Per agent | Instruction. Usually followed, not guaranteed |
| 2 | `settings.json` flags | Claude Code | Unreliable, see below |
| 3 | Claude Code hooks | Claude Code | Deterministic within a session |
| 4 | **Git hooks** | **Every tool** | **Deterministic at the git layer** |

Layer 4 is the one that makes this universal. Claude Code, Codex, Cursor, a paste
out of a chat window, a tool installed next year, or a human typing: all of it
reaches git eventually, and new content passes through the same gate: a commit, or a
patch applied with `git am`. Merges, cherry-picks, reverts and rebases carry commits that
were already made: content already in HEAD or in the commit being brought in is not judged
again, but anything new in the result (a conflict resolution, say) is checked for secrets,
conflict markers and open review findings. They keep their messages as they were, except
that a merge or cherry-pick finished with `git commit` (or `git cherry-pick --continue`)
after a conflict runs the message hook like any commit, so attribution trailers are then
removed. `git rebase --continue` does not run it. At an interactive-rebase "edit" stop,
new content committed with `git commit` or `git commit --amend` is scanned, but changes
staged and left for `git rebase --continue` to commit are not: git commits them without
running any hook.

**On layer 2.** `includeCoAuthoredBy: false` is set because it is harmless if it
works, but it has been reported as inconsistently honoured, and a
`Claude-Session:` trailer has been reported as driven server-side.
`attribution: {commit, pr}` is *not* set, because that key is unverified.

---

## What gets installed where

**Shared** (`~/.ai-rules/`)

Each install is a complete copy under `releases/`; `current` points at the newest and
`bin`, `engine`, `rules`, `config`, `skills`, `shell`, `agents` and `RULES.md` are links
into it, so everything switches at once. The newest three releases are kept.

| Path | Role |
|---|---|
| `bin/content-hygiene` | Scanner: hidden text, characters, placeholders, scaffolding, acrostics |
| `bin/check-deps` | Imports not declared in the project manifest (a language with no manifest at all is not checked) |
| `bin/commit-gate` | The pre-commit checks beyond hygiene: secrets, merge conflict markers, open high or critical findings in a security review stamp |
| `bin/harness`, `bin/context-manager.py`, `engine/` | The project engine (see `docs/ENGINE.md`) |
| `RULES.md`, `rules/` | The rules, their detail files and the domain rules |
| `harness-exclude`, `trusted`, `trusted-owners` | Yours to edit. `harness-exclude` is created once; `trusted` lists repos where the engine may write tracked files; `trusted-owners` opts fresh clones from listed host/account pairs into trust. A `harness-exclude` line turns the commit gate off only once you confirm it in your terminal (`harness exclude PATH` or `harness confirm`) |
| `engine-skip` | Folders the engine does not set up but the commit gate still guards. The installer puts its own checkout here |
| `data/` | The engine's state and the gate's records: the owner's confirmations (`confirmed.json`), the gate's per-repository records (`git/`), the review ledger copies (`ledgers/`), where `claude` and `git` are (`claude-path`, `programs.json`) and session records. A Claude Code session cannot write here |

**Claude Code** (`~/.claude/`)

| File | Role |
|---|---|
| `CLAUDE.md` | Rules, generated from `rules/RULES.md`, loaded every session |
| `hooks/pre-write-guard.sh` | PreToolUse on Write, Edit, NotebookEdit: blocks defective writes |
| `hooks/post-write-audit.sh` | PostToolUse: reports unresolved imports |
| `hooks/session-start.py`, `hooks/prompt-route.py` | Project setup, the session-start summary, model and task notes |
| `hooks/project-lifecycle.py` | PostToolUse, Stop, PreCompact and SubagentStart: asks once for progress, decisions and pitfalls to be recorded after a turn that changed files, and gives each subagent a short project brief; never blocks |
| `hooks/pre-commit-review.sh` | PreToolUse on Bash, PowerShell and Monitor: holds back a command that may write a commit while the commit gate would block it (open critical or high findings, secrets, conflict markers), and the owner-only commands; a missing review only gives a note |
| `hooks/review-guard.sh` | PreToolUse on Write, Edit and NotebookEdit and on MCP tools, PostToolUse, SessionStart, Stop, SessionEnd and ConfigChange: holds writes to the owner's files and command-running MCP tools, blocks a project settings reload that sets `disableAllHooks` or a guarded `env` key, and records review stamps in the ledger |
| `skills/`, `agents/`, `commands/` | All skills, the ten subagents, the 15 slash commands |
| `settings.json` | The hooks above, with `"onFailure": "block"` on every PreToolUse and ConfigChange entry (a hook that crashes or times out then holds the call; the key needs Claude Code v2.1.295 or later), and `Read(~/.claude/skills/**)`; merged, your other keys and hooks kept, with numbers and non-ASCII text written as they were. A symlinked file is written through its link and the file's mode is kept (a new one is created private). A file the installer cannot safely rewrite is left untouched, the hooks are then not registered, and the installer says so and exits 1: one that is not valid JSON (comments and trailing commas are not JSON), is read-only, sits in a folder the installer cannot write (the new copy is made beside it), repeats a key within one object (only the last would survive a rewrite), or whose `hooks` or `permissions` have an unexpected shape |

**Codex** (`~/.codex/`) gets `AGENTS.md` and all skills. **Gemini CLI** (`~/.gemini/`)
gets `GEMINI.md` and all skills. **OpenCode** (`~/.config/opencode/`) gets `AGENTS.md`;
it reads skills from `~/.claude/skills/`, so no second copy. In Codex's `AGENTS.md` and
Gemini's `GEMINI.md` the rules go between `<!-- BEGIN ai-dotfiles:rules -->` and
`<!-- END ai-dotfiles:rules -->`, and your own text in the file stays as it is.

Any other rules file you edited by hand is copied to `<file>.bak-<time>` before it is
regenerated. A file the installer wrote itself, and has a record of writing, is
replaced without a backup. The first run of this installer over files from an older
version has no such record, so it backs each of them up once. A symlinked rules file
keeps its link.

**Git** (`~/.git-templates/hooks/`; a symlinked `~/.git-templates` or hooks folder is not written through: the installer says so and exits 1)

| File | Role |
|---|---|
| `commit-msg` | Strips AI attribution trailers; scans the message for secrets |
| `pre-commit` | Blocks hygiene violations, secrets, merge conflict markers and open high or critical review findings in the staged content |
| `reference-transaction` | Checks every branch and tag update for secrets, conflict markers and open ledger findings, `--no-verify` commits included |
| `pre-push` | Checks the commits a push sends that the remote does not hold |
| `pre-applypatch`, `applypatch-msg` | During `git am`, hand each patch to our type-marked `pre-commit` and its message to our type-marked `commit-msg`; they do nothing when the hook beside them has the wrong type, is not ours, or is a symlink |
| `post-checkout`, `post-merge` | Keep a project's setup current; never fail the git command |

Every installed hook runs an executable `<hook>.local` first. It then exits successfully
without scanning, rewriting, or starting the engine when the repository is covered by
`harness-exclude` (a worktree or submodule of a listed repository is covered too) or has
`.harness-skip`. `pre-commit` is stricter about `.harness-skip`: it
counts only when it is yours (untracked, or in a repository you trust), and even then it turns
off only the hygiene scan and the review notes; secrets, conflict markers and findings already
in the review ledger still block. Only a confirmed `harness-exclude` line turns every check off;
a line nobody confirmed keeps the engine out but not the gate. A `.harness-skip`
committed in someone else's repository turns nothing off. If the exclusion check cannot run
or read its file, the hook keeps its earlier behavior.

A hook of yours with the same name is kept as `<hook>.local` and runs first when it
is executable; its mode is not changed, so a hook you had switched off stays off. If
both the hook and its `.local` are yours, ours is not installed for that hook, and the
repo or the template folder is reported as partly installed, and the installer exits 1.
When `pre-commit` is left alone this way, or because it is a symlink, our
`pre-applypatch` is not installed either, and the same goes for `commit-msg` and
`applypatch-msg`, so `git am` never runs your hook out of turn. If an earlier install
had kept your `pre-applypatch` or `applypatch-msg` as `.local`, removing ours puts
yours back under its own name, and the installer says so. A `.local` that is an
exact copy of our hook is removed, since it would only run twice; one you changed is
kept. A hook that is a symlink is left alone. Our own
hooks are replaced on every install, so put changes in `<hook>.local`, not in the
hook. If `init.templateDir` already points somewhere else, it is left alone and no
template hooks are installed. Without git, `init.templateDir` cannot be read: the hooks
are still written to `~/.git-templates`, the installer says the setting was not read,
and the step fails until git is installed.

A skill folder is replaced whole on install, so do not keep notes inside one. A skill
the repo no longer has is removed; a skill of your own under another name is kept. The
ten subagents and 15 slash commands are overwritten by name.

`AI_RULES_HOME` moves the shared folder away from `~/.ai-rules`. The installer writes that
folder and its python3 into each git hook, so the git hooks ignore the variable when they
run. The Claude Code hooks and the engine read it at run time, so it has to be set in the
environment of your shell and your tools as well; otherwise they look in `~/.ai-rules`. The
Claude Code command hook holds a command that sets it.

**zsh** (`~/.zshrc`, or `$ZDOTDIR/.zshrc` when `ZDOTDIR` is exported): one marked block
that sources `~/.ai-rules/shell/harness.zsh`. If you set `ZDOTDIR` in `~/.zshenv`
without exporting it, the installer cannot see it; move the block to the right file.

OpenCode limit: a project-level `AGENTS.md` takes priority, and the global file
is not loaded in that project. Codex limit: global plus project `AGENTS.md`
share a 32 KiB cap, and the global file uses about 7 KiB.

Cursor and Windsurf keep global rules in their app settings rather than a file.
`agents/cursor/` prints the paste step when Cursor is installed; Windsurf has no
agent folder: paste `rules/paste-into-chat-ui.txt` there, or rely on a
project-level `AGENTS.md`. See `README.md` for adding an agent.

---

## Verify

```bash
~/.ai-rules/bin/content-hygiene FILE...         # exit 0 clean, 1 blocked, 3 a file missing or unreadable
python3 -m unittest tests.test_hygiene_cases     # the scanner's case table, from this checkout
```

Claude Code: `/memory` lists `~/.claude/CLAUDE.md`, `/skills` lists
`ai-content-forensics`. Restart the app first so the new `settings.json` loads.

Codex: `head ~/.codex/AGENTS.md` shows the rules.

Write hook:

```bash
printf '{"tool_name":"Write","tool_input":{"file_path":"/tmp/t.py","content":"# TODO: implement logic\\n"}}' \
  | ~/.claude/hooks/pre-write-guard.sh
```

Expect the findings and exit code 2.

Git layer, the important one:

```bash
cd /tmp && rm -rf ht && mkdir ht && cd ht && git init -q
git config user.email t@example.com && git config user.name Test
printf 'const m = \xe2\x80\x9chi\xe2\x80\x9d;\n' > app.js && git add app.js
git commit -m "test"
```

Expect the commit to be blocked with a curly-quote finding.

Review gate (in a repo with something staged and no review yet):

```bash
printf '{"tool_name":"Bash","tool_input":{"command":"git commit -m x"},"cwd":"%s"}' "$PWD" \
  | ~/.claude/hooks/pre-commit-review.sh; echo "exit $?"
```

Expect exit 0 and a JSON `systemMessage` saying the review has not run. With a stamp that
lists an open high finding, expect "Commit held back" and exit 2. `harness review --status`
prints the fingerprint and the verdict without running anything.

---

## App UIs with no config file

ChatGPT and Claude chat take rules through account settings, not a file, so
`agents/chatgpt-app/` and `agents/claude-app/` print the step on every install.
The setting is per account: once saved, it applies to the desktop app, web and
mobile. Copy the text with:

```bash
sed -n '3,$p' rules/paste-into-chat-ui.txt | pbcopy
```

About 1,400 characters, which fits the smallest known limits:

- **ChatGPT** - Settings, Personalization, Custom instructions, the "how should
  ChatGPT respond" box. 1,500 characters on Free and Go, 5,000 on paid plans
  (reported July 2026).
- **Claude** - Settings, the personal preferences field. Guides report a 1,500
  character limit; not confirmed on Anthropic's own pages.

The Claude app's Code tab is Claude Code and is already covered by
`agents/claude-code/`.

This is instruction only. There is no enforcement layer inside a chat app; what
you paste out of one still meets the git hooks.

---

## Hook behaviour

Both hooks use one scanner, `bin/content-hygiene`. It sorts a file into code, prose
(`.md`, `.mdx`, `.txt`, `.rst`, `.adoc`, `.org`, `.tex`, and `LICENSE`, `README`,
`CHANGELOG` and the like without an extension) or data (`.json`, `.yaml`, `.csv`,
`.html`, `.xml`, `.po`, `.ipynb` notebooks and similar). Manifests and CI workflows count as code whatever
their extension (`package.json`, `*requirements*.txt`, `requirements/*.txt`, `constraints*.txt`,
`pyproject.toml`, `setup.cfg`, `pom.xml`, `environment.yml`, `pnpm-workspace.yaml`, `renovate.json`,
Compose files and their overrides, `.github/workflows/*`, `.gitlab-ci.yml` and `.gitlab/**/*.yml`,
`.travis.yml`). In GitHub Actions, free text stays text in flow maps with bare, single-quoted or
double-quoted keys, flow sequences and block scalars, including `env:`/`variables:` maps and
concurrency. `${{ }}` expressions
are always judged exactly, including expressions with quoted braces. A `with:` input for a
repository, ref or path, any input with `version` in its name, and an input named
`url`, `uri`, `host`, `hostname`, `endpoint`, `server` or `registry` must be exactly
what it looks like. The same applies to keys ending in `-url`, `_url`, `-uri`, `_uri`,
`-host`, `_host`, `-endpoint`, `_endpoint`, `-server`, `_server`, `-registry` or
`_registry`, and to values that look like a URL or host.

Blocked in every kind of file:

- hidden text: Unicode tag characters (invisible ASCII a model still reads; the
  England, Scotland and Wales flags are the only exception), variation selectors where
  none belongs (after plain text, a letter, box drawing or a symbol with no emoji form),
  runs of eight or more private-use characters, blank lookalikes such as
  the Hangul filler or the braille blank, zero-width characters outside the scripts
  that use them, word joiner, unassigned code points that show as nothing, and any
  other invisible format character (a soft hyphen inside a word is the exception: a
  warning in prose and data, where it marks a hyphenation point)
- control characters: escape sequences, a carriage return inside a line, backspace, NUL
  (a file whose only line breaks are carriage returns is read as old Mac text in prose,
  data and Python; in other code each lone carriage return is a finding)
- an invisible character written as an escape or a character reference (`\U000E0041`,
  `\u200b`, `&#xE0041;`) in code and data; a warning in prose. The escape is judged
  without its neighbours, so it blocks even where the raw character would be allowed: a
  Persian joiner, an emoji sequence or a heart with its selector, as `json.dumps` writes
  them (`\u200c`, `\u200d`, `\ufe0f`), or `&shy;` and `&rlm;` in HTML. Code whose job is to
  strip such characters (a BOM or zero-width remover), and data written that way, need the
  opt-out marker
- unfilled placeholders and code elided with a "rest of the implementation" comment
- generation scaffolding: model self-reference, leaked tool tags or citations
- model and tool names spelled by consecutive initials, or attribution phrases of at
  least three consecutive first words

Blocked in code and data, a warning in prose: bidirectional controls.

Blocked in code, a warning in prose and data, where they can be content:

- spaces that are not the plain space, full-width, circled and mathematical styled
  letters
- lookalike words: Latin mixed with Cyrillic, Greek, Armenian or Cherokee letters that
  read as Latin. A word of up to four letters that mixes Latin with the small Greek
  alpha, gamma, kappa, rho (or the rho symbol), sigma or upsilon (rho plus `max`, common
  in numeric code) is a warning, except in a manifest or workflow, where it is blocked.
  Nu, iota and omicron with a suffix are always blocked (nu plus `min` reads as `vmin`).
  In code, a name made only of such letters, or a single one standing
  alone (a Cyrillic `о` as a variable), is blocked unless a real word of each of its
  scripts is in the code within three lines; a whole word of them inside a
  string or a short comment is a warning, and a single letter there is not reported.
  A name that Python and other tools read as a different plain-ASCII name (a script
  `ℯ`, a ligature, full-width letters) is blocked in code, outside strings and
  comments. Superscripts, subscripts and circled numbers (`m²`, `H₂O`) cannot be part
  of a name and are not reported. Also blocked in code: a name that reads as another
  name in the same file (`user_а` beside `user_a`; one Greek letter with an index, `ρ0`
  beside `p0`, is exempt), and a digit of another script
  inside a name with no letter of that script (a Bengali `০` in `t০ken`). In prose and data, words made only of another script's letters are
  that language and are not reported.
  A host name (after `://`, after `user@`, or a bare dotted name whose last label is 2-24
  ASCII letters and is not a common file extension, when no `(` or method chain follows)
  with such a word in it is blocked everywhere, in
  prose, strings, comments and shell arguments too, unless a good share of the letters of
  that label, judged on its own, are real letters of one script (a Russian domain). In code
  outside strings and comments, only `://` and the dotted `user@host` shape mark a host.
  Compact or spaced matrix expressions (`W@x`, `A @ B`) and line-start decorators do not.
  Julia, Lean, Agda, Haskell and Idris keep mathematical letter styles distinct, so
  their conventional mathematical names are not folded to ASCII (monospace and
  sans-serif letters, which look like ASCII, are still blocked, and so is a multi-letter
  name that reads as another name in the file).
- a pair of curly quotes used as string delimiters (`x = “hi”`, `print(“hi”)`: the
  opening one right after `=`, `(`, `,`, `:`, `[`, `{` or `return`, its partner right
  before `)`, `]`, `,`, `;`, `}`, a line comment or the end of the line, with letters or digits
  between), and a non-breaking or other odd space where code needs a plain one (in a
  language the scanner parses; in a manifest or a file type it does not, a warning). In files
  that mix code and a page (JSX, TSX, a `.js` file with JSX tags in it, Vue, Svelte,
  Astro, PHP, ERB, EJS, Handlebars, Jinja, Twig) only the code counts: `<script>` and `<style>` blocks, Astro frontmatter,
  PHP and template-language code blocks, and JSX outside the text between
  tags. The page text around them is prose. These break the program. Strings and
  comments are found across lines (docstrings, block comments, template literals,
  heredocs) for the common languages; in a language the scanner does not know, these
  are a warning, since it cannot tell text from code there

Curly quotes, dashes and the ellipsis anywhere else in code (a string, a comment, JSX
text, a heredoc, a regex class like `/[“”]/`) are a warning, not a block: they are text there, and a stray one in
real code is a syntax error the compiler reports. The middle dot is a warning
everywhere. A math sign that looks like an operator (`−`, `×`, `÷`, `→`, `≤`, `≠`)
in code outside strings and comments is a warning too.
- eight or more private-use characters spread through a file are blocked in prose and
  data and a warning in code, where terminal and editor configs use icon fonts

In prose only: a template slot such as `[Name]` or `[Company]` is blocked, other
bracketed words (`[Unreleased]`, `[Enter]`) are a warning, and a chat opener or closer
("Certainly!", "I hope this helps") is blocked on the first or last lines of a file
and a warning elsewhere. Text that a rendered page hides (an HTML comment on one line
or many, an element styled out of sight, a link title) is a warning when it reads
like an instruction to a model.

Characters that a writing system needs are allowed where they belong: joiners inside
emoji sequences and in Arabic, Persian and Indic text, direction marks in right-to-left
text, the zero-width space between Thai, Lao, Khmer and Myanmar words, the ideographic
space and full-width letters in CJK text, a byte order mark at the start of a file
(a warning), Greek letters such as delta or lambda in code.

A file with a text extension is always scanned: NUL bytes and invalid UTF-8 are
reported, not treated as a reason to skip it, and UTF-16 with a byte order mark is
decoded.

**`pre-write-guard.sh`** covers Claude Code's file tools only: a file written through the
Bash tool (`sed -i`, a redirect, a heredoc) is not seen by it, and only the git hooks
catch that. It runs the scanner on `Write`, `Edit`, `NotebookEdit` and
multi-edit content before it reaches disk, and blocks on a hard
finding. New text larger than 2 MB (2,000,000 bytes) is held as "not-checked" rather than
scanned in part. It gives the scanner the full path, so a workflow file is judged as code. An
edit is judged where it lands: the file on disk is scanned before and after the edit is
applied, and a finding counts when it is on a line the edit changed or was not in the
file before. So text inside a docstring stays text, new code that closes a string is
seen as code, an edit (or a deletion) that turns old text into code is charged with
what that exposes, and an old finding elsewhere in the file is not charged to the edit.
When the file after the edit has more hard findings than the scanner lists (200), the
guard rescans from the first changed line to the end (from line 1 when the edit deletes
the first line), so old findings cannot hide a finding
the edit exposes farther down. A file-wide count (private-use characters, selectors, joiners) the file
already had is not charged to an edit unless the count grows, the edit brings in such a
character, or those characters no longer read in their old order with at most some left out
(lines that trade places are charged). The guard counts private-use characters and selectors
itself too, so an edit that adds to them is charged even where the scanner leaves out the
file-wide row. Old text is matched the way Claude Code matches it (as written, then with curly
quotes made straight, then with `\uXXXX` escapes read as characters or written as them), and the
new text is given the quote style or escapes Claude Code gives it, so the guard scans what lands
on disk. An edit that cannot be placed is judged on its own, without the first-line and
last-line rules. A multi-edit with an edit Claude Code refuses (its old text is not in the
file even so, or is there more than once without `replace_all`) is judged on its new text alone:
nothing is written, so a block costs nothing. The file is read the way Claude Code reads it
(UTF-16 by its byte order mark, invalid UTF-8 bytes replaced, CRLF line ends matched as LF). An
edit to a file larger than the scanner reads (2 MB as UTF-8) is judged on its new text alone when
it only adds text (each old text kept whole in its new text), and is otherwise a block
("not-checked"). A
relative path is read from the hook input's `cwd`, or else the folder the hook started in. A notebook cell edit that gives no cell type takes the type of the
cell it replaces; a cell that cannot be found is judged as code. It needs only `bash` and `python3`. The opt-out marker counts when it is in
the file: in the text of a whole-file write, or in the first 30 lines of the file on
disk and remains in the first 30 lines after an edit. A marker added by an edit does not excuse that edit. When an edit cannot be placed in time the marker does not excuse it; when it cannot be placed at all, the marker excuses it only if no old text reaches into the marker and the marker stays in the first 30 lines.

**`pre-commit`** applies the same hard checks to the content being committed (the
staged bytes of each file, not the copy on disk and with no encoding conversion) and
blocks the commit. It judges
each added or changed file as a whole, not only the changed lines; a file that was
only moved is not judged again, unless the move changes how it is judged (a new
  extension, a name that makes it a manifest such as `requirements.txt`, or a move into
  `.github/workflows/`). It also prints the hidden-text warnings (bidirectional
controls, lookalikes, hidden instructions) without blocking. A staged text file larger than
2 MB blocks as "not-checked", since the scanner reads only its first 2 MB. `AI_HYGIENE_SKIP=1 git commit`
skips this hygiene scan only. `--no-verify` skips this hook, and with it the hygiene scan,
but not the commit policy: the `reference-transaction` hook below checks the commit as the
branch moves.

It also runs `bin/commit-gate` on the same staged copies, whatever turned the hygiene scan
off (`AI_HYGIENE_SKIP=1`, a `.harness-skip` of yours, a merge in progress, a missing
scanner). A file whose content only changed mode is left out. That blocks on secrets:
private keys with key data after the header (also base64-encoded, as in a Kubernetes Secret,
and PuTTY keys), cloud and provider tokens, AWS secret keys in a credentials file, credentials
in URLs (an empty user included), env files (`.env`, `.env.production.local`, `.envrc`,
`*.env`) and `.netrc` files that give a secret-named key a value. UTF-16 and UTF-32 files are
decoded first. The value is never printed and no config turns it off; every byte of a file
up to 20 MB is scanned, binary or not. A documented sample URL credential, env line or netrc
password may carry `hygiene:allow-secret` on its line; that marker never covers a private key
or a provider token, and a few well-known samples (`scott:tiger`, `user:password` and the
like) pass without it. It blocks on unresolved merge conflict markers of 7 or more
characters, with or without a label, whatever the line endings, so `conflict-marker-size`
in `.gitattributes` does not hide them. And it blocks on open high or critical findings in
`.harness/reviews/<fingerprint>.json`, the security review stamp for exactly the staged diff,
or in the review ledger (`ai-dotfiles-review-ledger.json` in the repository's git directory)
on files staged now or on staged content equal to a flagged file. Each scan batch has 60
seconds; a file not finished by then blocks as "not-checked". That check runs before
anything else can end the hook, so a commit that only deletes or moves files is judged too.
With no stamp at all it prints "security review not run" once and lets the commit through.
`.harness/config.json` can turn the conflict and review checks into warnings
(`{"commit_gate": {"conflict": "warn", "security_review": "warn"}}`); the review one counts
only in a repository you trust, and neither counts when anything under `.harness/` is
tracked in a repository you have not trusted. A new or changed `.harness/config.json` counts
only after you run `harness confirm` in that repository from your own terminal. The policy is in
`docs/ENGINE.md`; run
`~/.ai-rules/bin/commit-gate --self-test` to check the patterns.

The rest of this section summarises the commit gate's hooks. The full policy, with every case
each hook reads and holds, is in [docs/ENGINE.md](docs/ENGINE.md#commit-policy).

**`pre-commit-review.sh`** reads every command Claude Code runs through its Bash, PowerShell
and Monitor tools. A command in plain words whose programs only read or print (`ls`, `cat`,
`grep` and the like), and a plain `git status`, `log`, `diff`, `add`, `checkout`, `switch` or
`fetch`, are let through by the shell script without starting Python. Everything else goes to
the engine, which:

- runs the commit gate (the review stamp, the review ledger, secrets and conflict markers) on
  what the command may commit: `git commit` in any form it can read, other git commands that
  write commits or move branches without the pre-commit hook (merge, cherry-pick, rebase,
  `update-ref`, `reset`, `commit-tree` and similar), and anything that may run git where it
  cannot be read (`eval`, `sh -c "$x"`, a pipe into a shell, scripts, task-runner recipes, an
  editor's `!` commands). It holds the command only when the gate would block it, or cannot
  judge it in advance; otherwise the command runs, with a note when the review has not run.
  `git stash` is not held: `refs/stash` is not pushed by default.
- holds what only the owner decides, whatever the gate says: anything that moves or skips
  git's hooks (`core.hooksPath`, config includes, `GIT_CONFIG_*`, `--template`,
  `init.templateDir`, `git push --no-verify`), a git setting that names a program (a pager,
  editor, external diff, filter, credential helper and the like, unless the value is `true`,
  `false`, `cat`, `less` or similar), `git config --edit`, `AI_GATE_BYPASS`, setting
  `AI_RULES_HOME` or `GIT_EXEC_PATH`, `harness review --accept`, `harness trust`,
  `harness-exclude`, `harness.off`, a write to an owner file (listed under `review-guard.sh`
  below), typed commands that fake or open a terminal (a program the hook cannot read can still
  fake one: see Limitations), and a commit in the ai-dotfiles checkout the
  install came from.
- judges commits and pushes itself where git's effective hooks path skips the engine's
  `pre-commit`, `reference-transaction` or `pre-push` (a hook manager that does not call them,
  or hooks deleted or changed), and holds only a real finding. `install.sh --existing-repos
  <repo>` puts missing hooks back.

A release script or task recipe that runs a plain `git push` is left to the `pre-push` hook
when that hook is installed. A repository on a confirmed `harness-exclude` line gets no check,
except for changes to the owner's own setup. An error of the hook's own, or a run past 20
seconds, holds the command; the settings entry also blocks when the hook crashes (Claude Code
v2.1.295 or later). Without
python3 or the engine, the command runs and the git hooks still check commits. Errors are logged
to `~/.ai-rules/logs/pre-commit-review.log`.

**`review-guard.sh`** guards the gate's own files and the settings that turn hooks off. Before a
Write, Edit or NotebookEdit it holds a change to a file only the owner changes, compared by file
identity: everything under `~/.ai-rules`, Claude Code's settings, hooks, agents and commands,
`~/.claude.json`, the shell startup files, `~/.git-templates`, the global git config, a git
folder's config and hooks, any `.harness/config.json`, and the code of the ai-dotfiles checkout
you installed from. Develop ai-dotfiles in a worktree under `.worktrees/`, which stays editable;
Claude Code is also held from committing in the installed checkout. It holds git config text
that loads another config or runs a program, a project settings change that turns hooks off,
and MCP tools that run commands. A ConfigChange hook blocks a project
settings reload that turns hooks off. After a Write or Edit under `.harness/reviews` it records
the stamp in the ledger at once. An error while judging holds the call; without python3 or the
engine it lets every call through. The full list is in
[docs/ENGINE.md](docs/ENGINE.md#commit-policy) (the Files item). These are guardrails: a program
run as you can still write the files.

**`reference-transaction`** runs whenever git is about to move a ref: a commit with or without
`--no-verify`, merge, cherry-pick, rebase, reset, `update-ref`, a pull. For branches, tags and
replace refs it judges the content of the new commits that no plain branch held before:
secrets, conflict markers and open review-ledger findings in new files, and secrets in new
commit and tag messages. A fetch is not judged, a tag that a fetch or clone writes is not
judged, and what they brought is judged when it lands on a branch, so a pull of upstream
commits is judged like local work. A symbolic branch or tag is refused. A clone's own first
branches pass. HEAD alone, the stash and notes are not judged. The commits it passed are kept
under `~/.ai-rules/data/git`, where git commands run in the repository cannot write. If the
check cannot run or does not finish in time, the update is blocked with "files were not
checked"; the deadline is 60 seconds plus 4 ms for each new object, up to 15 minutes. A held
update's message names the way back (`git rebase --abort`, `git merge --abort` or
`git reset --merge`).

**`pre-push`** scans every commit a push sends that the remote does not hold. What the remote
holds is only what it reports: its values for the refs pushed to and, when a pushed ref is new
there or more than 200 commits would be judged, the list `git ls-remote` gets from the push URL.
Local branches, remote-tracking refs and the gate's own records count for nothing. It has 120
seconds, raised by 4 ms for each new object up to 15 minutes. A push of upstream fixture
commits to a remote that lacks them (a new fork or mirror) is blocked; the owner pushes with
`AI_GATE_BYPASS=1 git push` in a terminal.

`AI_GATE_BYPASS=1 git ...` skips the gate's checks in these hooks for one command, with a
warning. It counts only when no `CLAUDE*` variable is set and the command runs in the
foreground of a real terminal; when python3 or the engine is missing, only the `CLAUDE*` check
applies. When `pre-commit`, `pre-push`, `reference-transaction` (for an update its shell fast
paths do not settle) or `commit-msg` (for a message that may hold a secret) cannot find python3
or the gate, they block and say so. Below git 2.28 git never runs `reference-transaction`;
`pre-commit` and `harness doctor` warn.

**`commit-msg`** removes, in any letter case: a `Co-authored-by`, `Co-developed-by`,
`Assisted-by`, `Generated-by`, `Signed-off-by` or `Reviewed-by` trailer that carries an
AI tool's own address; a `Co-authored-by`, `Co-developed-by`, `Signed-off-by`, `Assisted-by` or `Generated-by`
trailer naming a tool nobody is called (Copilot, Codex, ChatGPT, Claude Code, Claude
Opus and so on) with any address, or `Claude` with no address;
`Claude-Session:` and session links; and "Generated with [tool]" or "Created with
tool" lines that end at the tool's name. A message made only of such a line ends up empty, and git
then stops the commit; write a real message. `Co-authored-by: Claude <claude@example.fr>`
is taken to be a person and kept, and so is a sentence that mentions a tool.

### Where each layer lets things through

These are guardrails. The Claude Code hooks fail open when the scanner, python3 or the engine is missing, rather than stop your work. The commit gate's git hooks block instead (see above). Once a hook runs, a failure part way through blocks.

| Layer | Lets a write or commit through when |
|---|---|
| Scanner | the file has a binary extension (`.png`, `.pdf`, `.zip` and the like); the content is past the first 2 MB (the write guard and the pre-commit hygiene scan hold a text that large instead); more than a tenth of a file with no text extension is NUL or undecodable bytes; the hidden text uses a lookalike or trick it does not know, or is spread out under its thresholds: fewer than 16 variation selectors or Hangul fillers in a file, each in a place where one can belong, fewer than 8 private-use characters (in code, where icon-font glyphs are common, the file-wide count is a warning and only a run of them blocks), one presentation selector per emoji, or joiners and direction marks at a density real Persian, Arabic or Hebrew text could have. It checks characters and a few fixed phrases (read in the first 2,000 characters of each line) and does not judge what visible text says |
| Write guard | the scanner or `python3` is missing; the hook input is not readable JSON or the content is not text. A scanner or a guard that fails part way is a block ("not-checked"), not a pass. An edit is scanned twice, side by side (the file before and after the edit). A file of 100000 characters or more is scanned whole without the 200-finding cap when the scanner takes `--no-cap`; otherwise, only when the new file is over the cap, once more from the first changed line. Each scan has the time left of the guard's 12 seconds. Placing the edit in the file (or building a new file from a multi-edit) runs in a child process the guard can stop, until 5 seconds before the 12 run out; an edit that cannot be placed in time, or a child that cannot be started, is a block ("not-checked"). An edit that does not match the file, or a multi-edit that Claude Code refuses, is judged on its new text alone. The guard as a whole stops 12 seconds after its bash started, inside the hook's 15-second limit; a scan or a guard that has not finished in time is a block ("not-checked"), not a pass. It shows blocks only, never warnings |
| pre-commit | the staged files cannot be copied for scanning (it says so; `AI_HYGIENE_STRICT=1` blocks instead); content of a merge, cherry-pick, revert or rebase that is already in HEAD or in the commit being brought in (only new content in the result is checked for secrets, conflict markers and review findings, and the hygiene scan does not run; a patch applied with `git am` is scanned in full; a MERGE_HEAD, CHERRY_PICK_HEAD or REVERT_HEAD that names no commit makes it an ordinary commit); changes staged at an interactive-rebase "edit" stop are committed by `git rebase --continue` (only `git commit` or `git commit --amend` at the stop is scanned). A staged file whose name cannot be created on this disk (a name that is not valid UTF-8 on APFS, say) blocks the commit as "not-checked", since it cannot be copied out to scan; `AI_HYGIENE_SKIP=1` lets it through. A file the scanner has not finished within 60 seconds of its batch (files are scanned 200 at a time) blocks the commit as "not-checked" (bypass with `AI_HYGIENE_SKIP=1` if you know the file); the scan never runs open-ended; the scanner is missing, not executable or cannot start (it says so on stderr every time; `AI_HYGIENE_STRICT=1` blocks instead). A file that makes the scanner fail part way is reported as "not-checked" and blocks, so no content can switch the check off; `--no-verify` is used (`AI_HYGIENE_SKIP=1` skips only the hygiene scan). Warnings never block |
| commit-msg | the attribution is worded in a way the patterns above do not cover; the commit is a merge, cherry-pick, revert or rebase, where git keeps the message as it was (unless a merge or cherry-pick conflict is finished with `git commit` or `git cherry-pick --continue`, which runs it) |
| reference-transaction | the update moves HEAD alone, the stash or notes, or a remote-tracking ref; git is older than 2.28; a program writes refs or objects without the git binary (see Limitations) |
| pre-push | `git push --no-verify` typed in a terminal (the Claude Code hook holds it); `git send-pack` or `git http-push` typed in a terminal, which run no hook; a push made without the git binary (see Limitations) |
| Claude Code command hook | python3 or the engine is missing; the command is typed in a terminal rather than run by Claude Code; a program it runs sets a hooks path or writes inside `.git` from its own code |

**`post-write-audit.sh`** and the pre-commit dependency pass never block, and stop
after about 9 seconds whatever they are doing (in pre-commit, per batch of 200 files). Manifests
that are symlinks are not read, and at most 20 `requirements*.txt` files per project.
The standard library, packaging tools (`pip`, `setuptools`), Node built-ins (anything
under `node:`) and the project's own modules are not reported. They
report imports absent from `package.json`, `requirements*.txt` or
`pyproject.toml`, reading the files on disk. False positives are expected for monorepo aliases and
transitive imports.

**Opting out.** A file that must legitimately contain scanned characters carries
`hygiene:ignore-file` in its first 30 lines. The rules files and the forensics
references use it. In the write hook only, these are also exempt: the forensics
references named `skills/ai-content-forensics/reference/forensics-*` (other files in that
folder are checked), the hygiene tooling's own
files (`content-hygiene`, `pre-write-guard.sh`, `post-write-audit.sh`, matched by file
name only where they are installed), and anything under a `.trash-preview/` folder. These
exemptions apply only inside the resolved shared folder or `~/.claude/hooks`; similarly named
sibling folders are checked. A path containing `..` gets no exemption.

---

## Limitations

- **`--no-verify` skips the hygiene scan, not the policy.** The `reference-transaction` hook
  still checks secrets, conflict markers and review findings as the branch moves, and
  `pre-push` checks again before commits leave the machine. Only `AI_GATE_BYPASS=1`, typed by
  the owner for one command in their own terminal outside Claude Code, skips them, with a
  warning.
- **A program can still turn local hooks off.** An agent that runs arbitrary code as you can
  set a hooks path or an environment variable inside a program, or write files inside `.git`
  directly. No local hook can stop that; a hooks path left behind is caught before the next
  command that may commit. Such a program can also switch pre-push off for its own push, so only a
  server-side check (GitHub push protection or a CI secret scan) is a backstop for it. The Claude Code hooks are guardrails against mistakes and the obvious
  shapes, not a sandbox.
- **Writes and pushes without the git binary.** A program run as you (an agent's own code) can
  write refs and objects, or push, through a git library such as libgit2 or dulwich, or over
  raw HTTP with the stored token. No git hook runs for that and no local hook can see it. Only a
  server-side check closes this: GitHub push protection, or a secret scan in CI.
- **Commands you type in your own terminal.** The Claude Code hooks never see them, and
  `AI_GATE_BYPASS=1` from your terminal skips the gate on purpose. `git send-pack` and
  `git http-push` typed there run no git hook, so only CI catches what they upload. In a
  repository whose hook manager (husky and the like) does not call the engine's hooks, commits
  typed in a terminal are checked by no local hook; `harness doctor` names the manager and
  where to add the call.
- **Not confirmed in a live run.** `"onFailure": "block"` needs Claude Code v2.1.295 or later;
  that it holds a call when a hook crashes or times out, and that the PreToolUse hooks run for
  tool calls made inside subagents, have not been checked against a live Claude Code session.
- **Other accepted limits.** git older than 2.28 (no `reference-transaction`; `pre-commit` and
  `harness doctor` warn), behaviour on Linux, clock changes, races between a check and the write
  that follows it, and a full disk.
- **Server-side commits skip it.** Cloud agents never touch a local hook.
- **PR bodies are not covered.** Commit messages only. CI backstop:

```yaml
- name: Block AI attribution
  run: |
    if git log origin/main..HEAD --format=%B | grep -qiE \
      'Co-Authored-By:.*(Claude|Anthropic|Copilot)|Claude-Session:|Generated with \[Claude'; then
      echo "::error::AI attribution found in commit messages"; exit 1
    fi
```

- **History is not rewritten.** Existing commits keep their trailers.
- **New repos only, unless you bulk-apply.** `init.templateDir` covers repos you
  init or clone from now on; `--existing-repos DIR` adds them to repos up to four
  levels below DIR, worktrees included, skipping any that set `core.hooksPath` (husky and
  similar) or whose hooks folder is a symlink. A skipped hook-manager repository keeps only its
  manager's hooks: Claude Code's command hook judges commits and pushes there, and terminal
  commits are not checked (above).
- **An upgrade does not touch repos you already hooked.** Re-running `./install.sh`
  replaces only the template, so a repo hooked by an earlier release keeps that
  release's hooks, and with them that release's pre-commit checks. The installer says
  so when the hooks changed; `harness doctor` in such a repo prints a WARN line with the
  command, and `harness status --all DIR` shows `hooks=stale`. Update them with
  `./install.sh --existing-repos DIR`. Nothing updates them for you.
- The Claude Code command hook gives each git call 10 seconds and a whole run 20. A run past
  20 seconds holds the command. A git call that does not answer while checking a plain
  `git commit` gives a note, since the git hooks still check it, and holds a command that may
  commit without them.
- `harness review` runs `claude -p`, which skips Claude Code's workspace trust dialog, so it
  refuses a repository that is not on your trust list. It loads only your user settings
  (`--setting-sources user`), no MCP servers (`--strict-mcp-config`), and the review agents from
  `~/.ai-rules/agents/definitions` (`--agents`); the repository's `CLAUDE.md` is still read as
  instructions. It runs the `claude` found in the folder the installer recorded
  (`~/.ai-rules/data/claude-path`), or with no record from a fixed list of install folders;
  never one from your PATH.

---

## What this does not do

It does not affect the statistical text watermark, which has no opt-out. That is
also not what these layers target: the watermark lives in free word choices, so
code carries almost none of it, and models released before 2 August 2026 carry
none at all. What is controllable is attribution metadata and output quality.

A Unicode-stripping tool does not remove a watermark. It removes copy-paste
artifacts, which are a different thing.

---

## Maintenance

- Keep `rules/RULES.md` short. It is in context on every turn in every agent.
- When a rule is violated, rewrite that rule rather than adding another.
- Re-run `./install.sh` after any edit, and after installing a new agent.
- Re-verify volatile claims. Watermark coverage is per model version and goes
  stale on its own.

## Uninstall

There is no uninstall script. Undo the install in this order, from your own terminal: a
Claude Code session is held back from changing these files.

1. In each project the engine set up, run `~/.ai-rules/bin/harness remove`. It deletes
   the engine's blocks in `AGENTS.md` or `.harness/AGENTS.md`, its import block in
   `CLAUDE.md` or `CLAUDE.local.md`, `.harness/context.md`, `.harness/README.md`, the
   changelog, the generated area rules in `.claude/rules/`, the `project-*` skills in
   `.claude/skills/`, the `.harness/.gitignore` it wrote, the `.harness/index/` cache and
   the area rule and skill lines in `info/exclude`, and, where the engine set fieldbook up,
   fieldbook's rules blocks, and lists each one. It keeps your decisions,
   `.harness/config.json` and the fieldbook store, and writes `.harness-skip`, which you
   can delete once the engine is gone.
2. Git: in each repo, delete the hooks in `.git/hooks/` whose second line is
   `# ai-dotfiles hook: <name>` (eight of them), and rename any `<hook>.local` back to
   `<hook>`. Do this before step 6: a gate hook left behind blocks commits once `~/.ai-rules`
   is gone. Delete the review ledger `ai-dotfiles-review-ledger.json` in each git folder, and
   any other `ai-dotfiles-*` file an older release left there. Then
   `git config --global --unset init.templateDir` if it points at `~/.git-templates`,
   and delete `~/.git-templates`.
3. zsh: delete the lines from `# BEGIN ai-dotfiles:harness` to `# END ai-dotfiles:harness`
   in `~/.zshrc` (or `$ZDOTDIR/.zshrc`).
4. Claude Code: in `~/.claude/settings.json`, delete the hook entries whose command runs
   a script in `~/.claude/hooks/` named in the table above, and the
   `Read(~/.claude/skills/**)` permission. `review-guard.sh` has seven entries (PreToolUse
   twice, PostToolUse, SessionStart, Stop, SessionEnd and ConfigChange). Delete those seven
   scripts, the ten subagents in `~/.claude/agents/`, the 15 commands in
   `~/.claude/commands/` and the skills this repo ships (the folder names under `skills/`)
   from `~/.claude/skills/`.
   `~/.claude/CLAUDE.md` is generated; a `CLAUDE.md.bak-<time>` beside it is the copy
   of yours it replaced.
5. Other tools: in `~/.codex/AGENTS.md` and `~/.gemini/GEMINI.md`, the block from
   `<!-- BEGIN ai-dotfiles:rules -->` to `<!-- END ai-dotfiles:rules -->`; `~/.codex/skills/`,
   `~/.gemini/skills/`, `~/.config/opencode/AGENTS.md`, the shipped skills in
   `~/.hermes/skills/`, and `~/.chatgpt/` if an older release wrote it. The OpenCode rules file
   has a `.bak-<time>` copy when it replaced one you had edited.
6. Delete `~/.ai-rules` last (or `$AI_RULES_HOME`). That also removes the gate's records
   under `data/` (confirmations, judged commits, ledger copies, session records). Copy out
   `harness-exclude`, `engine-skip`, `trusted` and `trusted-owners` first if you want to keep
   them.

## Harness layer: agents, commands, config, bootstrap

What `install.sh` now installs beyond rules and skills:

- Subagents (`agents/definitions/*.md`): copied to `~/.claude/agents/` by the claude-code setup. Ten agents: planner, architect, code-reviewer, tester, security-reviewer, performance-optimizer, documentation-guide, qc-analyst, clean-code, api-documenter.
- Slash commands (`commands/*.md`): copied to `~/.claude/commands/`. 15 commands: `/harness-plan`, `/architecture`, `/harness-review`, `/test`, `/security`, `/optimize`, `/docs`, `/scope`, `/harness-design`, `/explain-architecture`, `/qc`, `/clean`, `/api-docs`, `/precommit`, `/harness-context`. Earlier releases named four of them `/plan`, `/review`, `/design` and `/context`, which clash with Claude Code's own; the installer removes an unchanged old copy, and `harness doctor` warns about one you kept.
- Shared copies under `~/.ai-rules/`: `rules/` (domain rules), `skills/`, `agents/definitions/`, `config/` (budgets, relevance, skill metadata), and `bin/` (only `check-deps`, `commit-gate`, `content-hygiene`, `context-manager.py`, `gate-excluded` and `harness`; any other file in the repo's `bin/` is not installed).
- Vendors: Cursor (paste step for user rules; project rules are `.cursor/rules/*.mdc` per repo), Hermes (skills to `~/.hermes/skills/`), Devin (reads `AGENTS.md` per repo; no local install).

Vendor coverage is limited to what each tool supports. Slash commands and subagents are installed for Claude Code only.

### Per project: automatic

`install.sh` also installs the project engine, the SessionStart and memory hooks, a `cd` trigger block in `~/.zshrc`, and `post-checkout` and `post-merge` git template hooks. Projects are then set up and kept current without any command. A git repo is set up without touching any tracked file until you run `harness trust` in it. Exclusions go in `~/.ai-rules/harness-exclude`, trusted repos in `~/.ai-rules/trusted`. The engine honours an exclusion line at once; the commit gate honours it only after you confirm it in your own terminal with `harness confirm` (or add it with `harness exclude PATH`, which confirms it). `harness doctor` lists lines that wait. Everything the engine does, and how to switch it off: `docs/ENGINE.md`.

Nothing installs itself. When the checkout you installed from has new commits of its own, a Claude Code session start says so once an hour at most; review them and run `./install.sh` there yourself.

```bash
~/.ai-rules/bin/harness status
~/.ai-rules/bin/harness doctor
~/.ai-rules/bin/harness trust
~/.ai-rules/bin/harness exclude PATH    # owner terminal only
~/.ai-rules/bin/harness confirm         # owner terminal only
```

The prompt hook's model note and task note go through the decision engine. Turn both off with `touch ~/.ai-rules/router.off`; `touch ~/.ai-rules/harness.off` turns the whole engine off. How the base and project layers combine: `docs/CASCADE.md`.

### Self-test

```bash
python3 ~/.ai-rules/bin/context-manager.py --self-test
~/.ai-rules/bin/commit-gate --self-test
test -x ~/.claude/hooks/prompt-route.py && python3 ~/.claude/hooks/prompt-route.py --self-test
python3 -m unittest discover -s tests
```

Config files are JSON rather than YAML so the tools run without PyYAML.
