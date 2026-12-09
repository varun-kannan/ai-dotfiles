---
description: Write QC test cases for staged changes or a path
argument-hint: [optional path]
---

Use the qc-analyst subagent. Scope: $ARGUMENTS

With no scope, it checks the staged changes, or the working tree when nothing is staged. Show the user the report path, the counts per group (pass, fail and error, rare) and any bug it found. Then hand the cases on its Automate list to the tester subagent, unless the user asked for the report only. Leave the manual checklist for the user.
