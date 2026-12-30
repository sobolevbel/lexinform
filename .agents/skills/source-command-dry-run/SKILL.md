---
name: source-command-dry-run
description: Preview a Lexinform pipeline run with live sources on a private copy. Exclude read-only audits.
---

# Preview reader messages

Use the [state copy and dry-run commands](../../../CONTRIBUTING.md#against-production-data)
in a dedicated shell. Stop if fetch or restore fails. Never reuse an audit database.

Default to the [preview without model calls](../../../CONTRIBUTING.md#dry-run-with-live-sources).
Keep change review disabled even when the user requests first-pass triage. In that case
cap first analyses, report the cost and leave batch submission off. Enable paid change review
only when it falls within the user's request.

Honor requested `--since`, `--full-track` and `--no-rcl` options. Report source failures,
phase counts, costs and every would-be reader message verbatim. Rank anomalies by reader
impact and note the coverage lost to disabled calls or unavailable sources. Do not edit code.
