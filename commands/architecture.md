---
description: Design a component or decision and record it
argument-hint: <design question or component>
---

Use the architect subagent in design mode on: $ARGUMENTS

This is the same flow as /harness-design. The architect stops whenever it needs an answer: profile questions, or one decision presented as options A to D. Show its questions or options to the user unchanged, wait for the reply, then call the architect again with the reply. Repeat until it reports that no decisions are open. Never pick an option for the user. Decisions are recorded in the project's decision bank under `.harness/`, not in docs/adr/.
