---
description: Clean up code without changing behaviour, with tests run before and after each change
argument-hint: [optional path]
---

Use the clean-code subagent. Scope: $ARGUMENTS

With no scope, clean only the files changed in `git diff`, `git diff --staged` and new untracked files. With a path, clean that file or folder. Files outside the scope are not touched.

Report each refactor kept or reverted and the test result before and after.
