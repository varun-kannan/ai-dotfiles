---
description: Document an HTTP API from its code into .harness/api/
argument-hint: <path> | --changed
---

Use the api-documenter subagent. Scope: $ARGUMENTS

With a path, document the endpoints under it. With `--changed`, first list the changed files with `git diff --name-only HEAD` and `git ls-files --others --exclude-standard`, then pass that list to the subagent so it re-documents only the endpoints those files define. With no argument, ask which path to document.

Show the files written, any breaking changes, and the items marked "inferred, confirm".
