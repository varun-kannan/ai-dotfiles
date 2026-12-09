# Data rare cases

### Unicode text
- Trigger: names and text with accents in decomposed form, emoji built from several code points, right-to-left scripts, or characters outside the Basic Multilingual Plane.
- Symptom: length limits cut a character in half; two visually equal names do not match; sorting and search miss entries; a database column rejects 4-byte characters.
- Reproduce: submit a name with a decomposed accent (e followed by a combining acute accent), a family emoji, Arabic text, and a 4-byte character; compare, search and truncate each.
- Expected: text is normalized (NFC) at the boundary; limits count what the user sees or are enforced in bytes consistently; storage accepts full UTF-8.

### Huge payloads
- Trigger: a very large request body, file, list or single field.
- Symptom: memory spikes, timeouts, a slow query, a crashed worker.
- Reproduce: send a body ten times the expected maximum, a list with a million items, and a 10 MB string in one field.
- Expected: size limits at the edge reject it with a clear error; lists are paginated; large files stream instead of loading whole.

### Empty, missing and null
- Trigger: an empty string, an empty list, a missing field, an explicit null, or whitespace only.
- Symptom: crashes on access, "null" or "undefined" shown to users, empty records saved.
- Reproduce: send each variant for every required and optional field.
- Expected: missing and null are handled the way the API contract says; required fields reject empty and whitespace-only values.

### Time zones and daylight saving
- Trigger: local times that do not exist (the spring-forward gap) or happen twice (the fall-back hour), users in different zones, a server not on UTC.
- Symptom: a job runs twice or not at all; a booking lands an hour off; reports split a day wrongly.
- Reproduce: schedule something at 02:30 local time on a spring-forward date and at 01:30 on a fall-back date; run with `TZ` set to a zone with daylight saving.
- Expected: store UTC with the user's zone name; scheduling picks a stated rule for missing and repeated times; tests pin the clock and zone.

### Precision and rounding
- Trigger: money or measures held as binary floats; currencies with zero or three decimal places; rounding rules that differ between systems.
- Symptom: totals off by a cent; line items that do not add up to the total; mismatches with the payment provider.
- Reproduce: add 0.1 and 0.2 in the money path; price items in JPY (no minor unit) and in a three-decimal currency; split 10.00 three ways.
- Expected: money is integer minor units or a decimal type with the currency's exponent; rounding mode is stated and matches the provider; splits assign the remainder deliberately.
