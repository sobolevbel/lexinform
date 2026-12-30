---
name: "source-command-product-review"
description: "Product-аудит lexinform — ищет продуктовые баги в отображении стадий, сообщениях и отслеживании законопроектов"
---

# source-command-product-review

Audit reader-facing behavior without code changes. Compare [editorial rules](../../../.claude/rules/messages.md)
and [stages](../../../.claude/rules/road.md) with the relevant sections of the
[legislative process](../../../docs/legislative-process.md) and actual renderings.
Use examples from Sejm, RCL and wykaz for a full review. Prefer saved evidence on a
[private copy](../../../CONTRIBUTING.md#against-production-data). Only use a
[dry run](../source-command-dry-run/SKILL.md) when requested.

Check that every card and update makes the current stage, completed event, next step, and current
reader action clear. Compare API semantics with rendered wording, especially third-reading `End`,
`closureDate`, promulgation versus entry into force, consultation windows, joint/urgent bills,
vetoes, agenda moves, and term rollover. Check successive messages, tags, and operator replies
for contradictions or missed actions.

Report findings by reader impact. Each needs a concrete scenario or message, code location, why it
misleads a reader, and a proposed correction. Finish with a prioritised, estimated fix plan.
