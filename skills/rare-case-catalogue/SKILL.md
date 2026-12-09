---
name: rare-case-catalogue
description: Rare failure cases with how to reproduce them (network, payments, device, concurrency, data, scale). Use when writing QC or test cases.
---

# Rare-case catalogue

Load only the files whose category matches the change. Each case gives the trigger, the symptom, how to reproduce it and the expected safe behaviour.

| File | Load when the change touches |
|---|---|
| `reference/network.md` | HTTP or socket clients, sync, uploads, retries, mobile or kiosk connectivity |
| `reference/payments.md` | charges, refunds, card terminals, wallets, offline payment queues |
| `reference/device.md` | mobile or desktop apps, background work, local storage, permissions |
| `reference/concurrency.md` | shared state, forms, caches, jobs, anything two users or tabs can touch |
| `reference/data.md` | user input, parsing, dates and times, money, serialization |
| `reference/scale.md` | queries, jobs, caches or limits that change at the next stage in `.harness/profile.md` |
| `reference/field.md` | always: cases seen in real projects |

## Using a case

Turn a matching case into a rare case in the QC report: keep its trigger, write steps for this project, and copy the reproduce method with the project's own tools. A case only matches when the changed code can actually meet that trigger; do not pad a report with cases that cannot happen.

## Adding a case

In this repo, append new cases to `reference/field.md` in the same four-field shape. Installed copies of this skill are replaced on every install, so in any other project record the case in the bank's errors file under `.harness/memory/bank/`, tagged `rare-case candidate`, and it can be moved here later.
