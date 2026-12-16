"""Checkpoint submissions, collect results and retire persisted batches."""

import logging
from collections.abc import Callable

from lexinform.errors import BatchNotSubmittedError, LlmUnavailableError, ServiceUnavailableError
from lexinform.models import BatchIntent, BatchProvider, BatchResult, LlmBatch, LlmBatchItem
from lexinform.ports import BatchBackend, BillRepository, Clock, StateCheckpoint
from lexinform.services.cost import CostLedger

log = logging.getLogger(__name__)


class BatchLifecycle:
    def __init__(
        self,
        repo: BillRepository,
        clock: Clock,
        ledger: CostLedger,
        batch: BatchBackend | None,
        provider: BatchProvider | None,
        resolver: Callable[[BatchProvider], BatchBackend | None] | None,
        checkpoint: StateCheckpoint | None,
        consume: Callable[[LlmBatchItem, BatchResult, BatchProvider], None],
        drain: Callable[[], None],
    ) -> None:
        self._repo = repo
        self._clock = clock
        self._ledger = ledger
        self._batch = batch
        self._provider = provider
        self._batch_resolver = resolver
        self._batch_checkpoint = checkpoint
        self._consume = consume
        self._drain = drain
        self._dry_run = False
        self._restored_collected: set[str] = set()

    def start_run(self, *, dry_run: bool) -> None:
        self._dry_run = dry_run
        self._restored_collected = {b.batch_id for b in self._repo.list_unforgotten_llm_batches()}

    def submit(self, intents: list[BatchIntent]) -> None:
        if self._dry_run:
            return
        for provider in ("anthropic", "openai"):
            provider_intents = [intent for intent in intents if intent.provider == provider]
            backend = (
                self._batch_resolver(provider)
                if self._batch_resolver is not None
                else self._batch
                if provider == self._provider
                else None
            )
            if backend is None:
                continue
            for group in _submission_groups(provider_intents):
                requests = [intent.request for intent in group]
                ids = [request.custom_id for request in requests]
                with self._repo.atomic():
                    self._repo.mark_batch_intents_submitting(ids)
                if self._batch_checkpoint is not None:
                    self._batch_checkpoint()
                try:
                    batch_id = backend.submit(requests)
                except BatchNotSubmittedError:
                    self._repo.mark_batch_intents_queued(ids)
                    raise
                with self._repo.atomic():
                    self._repo.save_llm_batch(
                        LlmBatch(
                            batch_id=batch_id,
                            provider=provider,
                            call_kind=requests[0].call_kind,
                            submitted_at=self._clock.now(),
                            status="submitted",
                            request_count=len(requests),
                            estimated_cost_usd=sum(req.estimated_cost_usd for req in requests),
                        ),
                        [LlmBatchItem.from_intent(batch_id, intent) for intent in group],
                    )
                    self._repo.delete_batch_intents(ids)
                if self._batch_checkpoint is not None:
                    self._batch_checkpoint()
                log.info("filed batch %s: %d request(s) with %s", batch_id, len(group), provider)

    def collect(self) -> None:
        self._drain()
        if self._batch is None:
            return
        errors: list[str] = []
        collected = False
        for batch in self._repo.list_open_llm_batches():
            try:
                backend = self._batch_backend_of(batch)
                if backend is None:
                    log.warning("batch %s waits for %s backend", batch.batch_id, batch.provider)
                    continue
                collected |= self._collect_batch(batch, backend)
            except ServiceUnavailableError as exc:
                errors.append(f"{batch.provider}/{batch.batch_id}: {exc}")
        if not self._dry_run and collected and self._batch_checkpoint is not None:
            self._batch_checkpoint()
        self._drain()
        if not self._dry_run:
            errors.extend(self._forget_collected(checkpointed=self._batch_checkpoint is not None))
        if errors:
            raise LlmUnavailableError("; ".join(errors))

    def _batch_backend_of(self, batch: LlmBatch) -> BatchBackend | None:
        if self._batch_resolver is not None:
            return self._batch_resolver(batch.provider)
        return self._batch if batch.provider == self._provider else None

    def _forget_collected(self, *, checkpointed: bool) -> list[str]:
        """Delete at the provider every batch whose answers are already in a persisted state."""
        errors: list[str] = []
        for batch in self._repo.list_unforgotten_llm_batches():
            # Unless checkpointed, this run's collections exist only until its dump is pushed.
            if not checkpointed and batch.batch_id not in self._restored_collected:
                continue
            backend = self._batch_backend_of(batch)
            if backend is None:
                continue
            try:
                backend.forget(batch.batch_id)
            except ServiceUnavailableError as exc:
                errors.append(f"forget {batch.provider}/{batch.batch_id}: {exc}")
                continue
            self._repo.mark_llm_batch_forgotten(batch.batch_id, forgotten_at=self._clock.now())
        return errors

    def _collect_batch(self, batch: LlmBatch, backend: BatchBackend) -> bool:
        now = self._clock.now()
        status = backend.poll(batch.batch_id)
        self._repo.mark_llm_batch_polled(batch.batch_id, status=status, polled_at=now)
        items = self._repo.list_llm_batch_items(batch.batch_id)
        if status == "failed":
            for item in items:
                self._consume(
                    item,
                    BatchResult(custom_id=item.custom_id, error="batch failed"),
                    batch.provider,
                )
            self._repo.mark_llm_batch_collected(batch.batch_id, completed_at=now)
            self._ledger.release(batch.estimated_cost_usd)
            return True
        if status != "ended":
            return False
        by_id = {item.custom_id: item for item in items}
        received: set[str] = set()
        for batch_result in backend.fetch_results(batch.batch_id, batch.call_kind):
            found = by_id.get(batch_result.custom_id)
            if found is not None and batch_result.custom_id not in received:
                self._consume(found, batch_result, batch.provider)
                received.add(batch_result.custom_id)
        for custom_id, item in by_id.items():
            if custom_id not in received:
                self._consume(
                    item,
                    BatchResult(custom_id=custom_id, error="batch item missing from results"),
                    batch.provider,
                )
        self._repo.mark_llm_batch_collected(batch.batch_id, completed_at=now)
        self._ledger.release(batch.estimated_cost_usd)
        return True


def _submission_groups(intents: list[BatchIntent]) -> list[list[BatchIntent]]:
    groups: list[list[BatchIntent]] = []
    current: list[BatchIntent] = []
    size = 0
    for intent in intents:
        payload_size = len(
            (intent.request.payload_json or intent.request.model_dump_json()).encode()
        )
        if payload_size > 100_000_000:
            raise BatchNotSubmittedError("one batch request exceeds the 100 MB payload limit")
        if current and (
            len(current) >= 100
            or size + payload_size > 100_000_000
            or current[0].request.call_kind != intent.request.call_kind
            or current[0].request.model != intent.request.model
        ):
            groups.append(current)
            current, size = [], 0
        current.append(intent)
        size += payload_size + 2
    if current:
        groups.append(current)
    return groups
