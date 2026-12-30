---
name: source-command-check
description: Run the Lexinform pre-commit checks and diagnose or fix failures within the requested scope.
---

# Local checks

Run `make check`. Add the [relevant checks](../../../CONTRIBUTING.md#the-check-before-every-commit)
for docs, web or HTTP wiring. A focused test run does not replace the full check before commit.

If fixes are requested, diagnose the first failure, check the intended behavior before changing
assertions and rerun after fixing it. Keep lint and type settings intact. Use `make format` only
for formatting fixes and review the diff for unrelated edits.

Report any skipped or failing checks. Honor `--commit <message>` after a clean run.
