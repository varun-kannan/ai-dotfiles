---
description: Security audit of the current changes, staged changes or a given path
argument-hint: [path | ref | --staged]
---

Use the security-reviewer subagent. Scope: $ARGUMENTS

With no scope, audit `git diff` and `git diff --staged` and every call site of functions they change. With `--staged`, audit only the staged changes and also write the security part of the review stamp in `.harness/reviews/`.

Show the counts by severity, every open critical or high finding with file and line, and the report path.
