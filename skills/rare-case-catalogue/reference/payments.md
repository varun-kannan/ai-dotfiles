# Payments and terminal rare cases

Use the payment provider's test mode and its published test cards for every reproduction. Never use a real card.

### Double charge on retry
- Trigger: the client or a job retries a charge after an error or timeout.
- Symptom: the customer is charged twice for one order.
- Reproduce: in test mode, make the proxy drop the first charge response so the client retries; count charges on the provider dashboard.
- Expected: every charge request carries an idempotency key derived from the order, and the provider returns the first result for the repeat.

### Timeout after charge
- Trigger: the provider charges the card, but the response times out before the app records it.
- Symptom: the order shows unpaid while the money is taken; support sees a charge with no order.
- Reproduce: hold the provider's response at a proxy past the client timeout, then release or drop it.
- Expected: the app marks the order as pending, looks up the charge by idempotency key or reference before any retry, and a reconciliation job settles leftovers.

### Reversal fails or races the original
- Trigger: a void or refund is sent while the original charge is still in flight, or the reversal itself times out.
- Symptom: both the charge and the reversal are lost, or the refund is sent twice.
- Reproduce: send a void immediately after a charge whose response is delayed at a proxy; then time out the void.
- Expected: reversals are idempotent with their own key, wait for the original's final state, and are reconciled like charges.

### Offline queue replay
- Trigger: a terminal or app stores payments while offline and replays them when the network returns.
- Symptom: duplicate charges after a replay that was cut off halfway; authorizations that expired while queued; the offline limit exceeded.
- Reproduce: queue several test payments offline, restore the network, and cut it again partway through the replay; then replay again.
- Expected: each queued payment has a stable reference so a replay is safe to repeat; expired ones are flagged for review; the offline amount limit is enforced before queuing.

### Duplicate submit
- Trigger: the customer double-clicks Pay, presses back and resubmits, or refreshes the confirmation page.
- Symptom: two orders or two charges.
- Reproduce: double-click the pay button with a throttled network; reload the page after submit.
- Expected: the button disables on first submit and the server rejects the second request with the same order or idempotency key.

### Card removed mid-transaction
- Trigger: a chip card is pulled from the terminal before the transaction completes.
- Symptom: the terminal shows an error but the authorization may already be approved; the app may record it as failed.
- Reproduce: on a test terminal with a test card, remove the card during authorization.
- Expected: the app reads the terminal's final status, reverses any approved authorization it will not complete, and tells the cashier the outcome plainly.
