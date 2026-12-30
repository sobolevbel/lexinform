---
name: source-command-migration
description: Add or verify an append-only SQLite schema migration for the Lexinform bot.
---

# SQLite migration

Check whether the value can be derived. Never store the computed next step.
Follow the [database rules](../../../.claude/rules/database.md) and
[migration checklist](../../../CONTRIBUTING.md#database-schema-and-migrations).
For a changed on-disk representation, also check [reader compatibility](../source-command-state-format/SKILL.md).

Add behavior coverage alongside the legacy restore test. Verify the migrated version and a
known bill on a [fresh copy](../../../CONTRIBUTING.md#against-production-data). Report the
state SHA. If unavailable, identify the unverified migration risk.

Record the version and rationale in the [schema reference](../../../docs/reference/database.md).
Keep migration, models, tests and documentation in one commit after verification.
