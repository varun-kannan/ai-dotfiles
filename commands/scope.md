---
description: Update the project profile, stage and growth plan
argument-hint: [new facts, or a stage to move to]
---

Use the architect subagent in scope mode. Request: $ARGUMENTS

With no request, the architect reviews `.harness/profile.md` and asks what has changed. Show its questions to the user unchanged, wait for the reply, then call the architect again with the reply. When the stage or a requirement changes, it marks the decisions that no longer fit and returns an ordered change list. Show that list; do not start changing code from it unless the user asks.
