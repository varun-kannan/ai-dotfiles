# Pending doc text: tokens

Text to merge by hand. Each section names the file and the place.

## README.md

In the command list, replace the `harness` line with:

```
  harness                   project engine CLI: status, doctor, tokens, trust, untrust, init, remove, plan, eval, learn
```

## docs/ENGINE.md

In "Token budget", replace the last sentence of the `harness doctor` paragraph ("It also reads your Claude Code transcripts ... which the engine does not control.") with:

It also reads your Claude Code transcripts and shows the measured median first-turn context of the last 30 days next to the estimates. Most of that is Claude Code itself, tool and MCP schemas, and plugins, which the engine does not control. When the median of the last 7 days is more than 20% above the median of the 7 days before, doctor prints a WARN line; it does not fail on it.

Then add this section after "Token budget":

## Measured tokens

The budgets above are estimates (characters divided by 4). `harness tokens` reads what Claude Code actually reported, from the session transcripts in `~/.claude/projects/<folder>/*.jsonl`. The folder is the project path with every character other than a letter or digit replaced by a hyphen, so `/Users/me/my_app.v2` becomes `-Users-me-my-app-v2`.

```
harness tokens                                   every project with sessions in the last 30 days
harness tokens --project PATH                    one project, with the first turn split by source
harness tokens --since 7d                        another window (h, d or w)
harness tokens --project PATH --compare 2026-12-01   before and after a change; every session unless --since is given
harness tokens --json                            the same numbers as JSON
```

Per session it takes the usage of each main-conversation reply (`input_tokens`, `cache_creation_input_tokens`, `cache_read_input_tokens`, `output_tokens`), counting a reply once although Claude Code writes one line per content block. The first turn is the input of the first reply: the fixed cost of starting a session. The table shows sessions, how many of them gave a first-turn sample, the median first turn, the cache hit ratio (cache reads over all input), total input and output, and the change of the 7-day median against the 7 days before.

Some sessions give no first-turn sample, because their first reply already carries an earlier conversation:

- a resumed session, recognised by replies copied from an earlier transcript or by a compaction summary before its first reply;
- a session whose first reply has no usage.

Their later replies still count toward input, output and the cache ratio. Subagent replies (`isSidechain`, and the files under `<session>/subagents/`) are reported apart and never count as a first turn. Compactions and replies without usage are counted.

With `--project`, the first turn of the newest session with a sample is split by source: the system prompt, rules files and listings Claude Code recorded in the transcript, hook additionalContext by hook name, and the first prompt. These are estimates (characters divided by 4). Where the transcript recorded no rules files or listings, which older Claude Code versions did not, the files on disk stand in and are marked "size now". What is left is printed as not attributed: tool schemas, parts of Claude Code the transcript does not record, and the error of the estimates.

Prompt and response text is read only to take its length. The output holds numbers, file names, paths and hook names, never text from a session.

The code is `engine/token_usage.py`. It is not `engine/tokens.py` because `engine.tokens` is already the chars/4 estimate the other modules import, and a submodule of that name would replace it.
