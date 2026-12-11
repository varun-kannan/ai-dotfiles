---
description: Find the project notes (decisions, API, architecture, features) for an area or query and read them, or list all with sizes
argument-hint: <area or query> | full
---

Map this project's `.harness/` knowledge for: $ARGUMENTS

If the argument is empty, ask for an area or query in one line and stop.

If the argument is `full`, run `~/.ai-rules/bin/harness context --full` from the project folder. It lists every indexed section as `file#section` with its size in tokens. Read each listed file once, skipping files already read in this conversation, then say in a few lines what in them bears on the current work.

Otherwise run `~/.ai-rules/bin/harness context -- '<argument>'` from the project folder, with the argument as one single-quoted shell word (escape any single quote in it). An area name such as `api` or `decisions` lists every section of that area; other text is ranked by relevance. Read the sections it points to that fit the task; an indented block under a line is that section's full text and needs no further read.
