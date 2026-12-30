---
name: "inspect-legislative-bill"
description: "Разобрать один законопроект на копии production state без изменений в проде"
---

# inspect-legislative-bill

Inspect one bill on a [private state copy](../../../CONTRIBUTING.md#against-production-data).
Use read-only SQL for saved evidence. Never publish or run the pipeline.

For live context use `lexinform show <number>` and `lexinform preview <number>` without
`--to` on a separate copy. Distinguish today's rendering from delivery history. Inspect the bill row,
`status_changes`, and `publications`, including pending, failed, unknown, and `joint_bill` rows.
Follow linked RPW, RCL, or wykaz records because they share a thread.

Explain the current substantive process stage (not a terminal `End` node), `next_phase` and
`is_over`; why its prefilter/analysis status arose; what the reader has seen; and what the next
run will do. When something is wrong, name the precise safe operator or CLI remedy; do not edit
code unless asked.
