# Concurrency rare cases

### Race between check and act
- Trigger: code reads a value, decides, then writes, while another request changes the value in between (stock count, balance, unique name).
- Symptom: overselling, negative balances, duplicate unique values.
- Reproduce: fire the same request 50 times at once (`xargs -P 50` over curl, or a load tool) against one record with stock of 1.
- Expected: the check and the write happen in one transaction with a row lock, a conditional update (`UPDATE ... WHERE stock > 0`) or a unique constraint.

### Double tap
- Trigger: a fast double tap or double click on a button that starts an action.
- Symptom: two requests, two records, two navigations.
- Reproduce: double-click with the network throttled so the first request is still open.
- Expected: the control disables while the action runs, and the server treats the second request as a duplicate.

### Two tabs or two devices
- Trigger: the same user edits the same thing in two tabs or on two devices.
- Symptom: one tab silently overwrites the other; a logout in one tab leaves the other half working.
- Reproduce: open the edit form in two tabs, save different values in each.
- Expected: the second save is rejected with a conflict and shows the newer value; session changes reach every tab.

### Stale cache
- Trigger: a cache keeps serving a value after the source changed (missed invalidation, a long TTL, a CDN).
- Symptom: users see old prices, permissions or settings; a fix seems not to deploy.
- Reproduce: read a value to fill the cache, change it in the database directly, read again.
- Expected: writes invalidate or update the cache; values where staleness is harmful (permissions, prices at checkout) bypass the cache or carry a short TTL.

### Lost update
- Trigger: two writers read the same record, change different fields, and both save the whole record.
- Symptom: one writer's change disappears with no error.
- Reproduce: load a record in two sessions, change field A in one and field B in the other, save both.
- Expected: optimistic locking with a version column rejects the stale save, or writes update only the changed fields.
