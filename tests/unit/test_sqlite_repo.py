"""The SQLite repository: queries, uniqueness rules, dump/restore and migrations."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from lexinform.adapters.sqlite_repo import MIGRATIONS, SCHEMA_VERSION, SqliteBillRepository
from lexinform.models import (
    DIGEST_NUMBER,
    ActInfo,
    AgendaItem,
    AmendmentsRecord,
    AnalysisRecord,
    ApplicantType,
    BatchItemMeta,
    BatchResult,
    BillContext,
    BillStatus,
    BillSubmission,
    CheckAspect,
    DeliveryAlert,
    DigestItemMeta,
    Editorial,
    Freshness,
    IncomingCommand,
    LlmBatch,
    LlmBatchItem,
    LocatedText,
    Mnemonic,
    ObservationBasis,
    ObservationMode,
    ProcessDetail,
    ProcessSummary,
    Publication,
    PublicationKind,
    PublicationStatus,
    RunMode,
    RunReport,
    SourceCheck,
    Stage,
    StatusChange,
    process_summary,
    stage_fingerprint,
    wykaz_summary,
)
from tests.fakes import FakeLlm, make_amendments
from tests.harness import RCL, RCL_CONSULTATION, RCL_ID, act, rcl_project, wykaz_entry
from tests.state_snapshots import dump_at_version

CHANNEL = "chan"


@pytest.mark.parametrize("pending", ["consumption", "accounting", "provider", None])
def test_prune_batch_payload_when_only_nested_location_remains(
    tmp_path: Path, pending: str | None
) -> None:
    now = datetime(2026, 11, 6, tzinfo=UTC)
    with closing(SqliteBillRepository(tmp_path / "retention.db")) as repo:
        repo.migrate()
        summary = ProcessSummary(
            term=10, number="3039", title="Frozen project", document_type="projekt", change_date=now
        )
        repo.upsert_summary(summary, now=now)
        repo.set_status(10, "3039", BillStatus.ANALYZED)
        batch = LlmBatch(
            batch_id="retention",
            provider="openai",
            call_kind="explanation",
            submitted_at=now,
            status="ended",
            request_count=1,
            estimated_cost_usd=0,
        )
        meta = DigestItemMeta(
            memo_key="explain",
            explanation=BatchItemMeta(
                input_chars=10,
                truncated=False,
                text_source="documents",
                source_kind="print",
                source_url=None,
                revision=1,
                text_sha256=None,
                located=LocatedText(summary=summary),
            ),
        )
        item = LlmBatchItem(
            batch_id=batch.batch_id,
            custom_id="explain",
            call_kind="explanation",
            term=10,
            number="3039",
            meta=meta,
        )
        repo.save_llm_batch(batch, [item])
        if pending != "consumption":
            repo.mark_llm_batch_item_consumed(
                batch.batch_id,
                item.custom_id,
                consumed_at=now,
                result=BatchResult(custom_id=item.custom_id, input_tokens=123),
            )
            repo.mark_llm_batch_collected(batch.batch_id, completed_at=now)
            if pending != "accounting":
                repo.mark_batch_item_accounted(batch.batch_id, item.custom_id, at=now)
            if pending != "provider":
                repo.mark_llm_batch_forgotten(batch.batch_id, forgotten_at=now)

        before = repo.dump()
        counts = repo.prune_history(before=now, memo_before=now)
        after = repo.dump()

        if pending is not None:
            assert counts["batch_payloads"] == 0
            assert after == before
        else:
            assert counts["batch_payloads"] == 1
            assert '"located":{' in before and '"located":{' not in after
            assert '"input_tokens":123' in after
            assert repo.prune_history(before=now, memo_before=now)["batch_payloads"] == 0
            repo.restore(after)
            assert repo.dump() == after


def _tracked(repo: SqliteBillRepository, now: datetime) -> list[str]:
    bills = repo.list_tracked(
        CHANNEL,
        closed_grace_days=30,
        pending_decision_max_days=1095,
        now=now,
    )
    return [b.number for b in bills]


def _publication(
    number: str, kind: PublicationKind, now: datetime, **overrides: Any
) -> Publication:
    fields: dict[str, Any] = dict(
        term=10,
        number=number,
        kind=kind,
        status=PublicationStatus.SENT,
        channel_id=CHANNEL,
        message_id=1,
        created_at=now,
    )
    fields.update(overrides)
    return Publication(**fields)


def _card_sent(repo: SqliteBillRepository, number: str, now: datetime) -> None:
    repo.create_publication(_publication(number, PublicationKind.NEW_BILL, now))


def _change(number: str, now: datetime, **overrides: Any) -> StatusChange:
    fields: dict[str, Any] = dict(
        term=10,
        number=number,
        old_fingerprint="a",
        new_fingerprint="b",
        new_stages=[],
        detected_at=now,
    )
    fields.update(overrides)
    return StatusChange(**fields)


def _submission(number: str, **overrides: Any) -> BillSubmission:
    fields: dict[str, Any] = dict(
        term=10,
        number=f"RPW/{number}/2026",
        title="t",
        date_of_receipt=date(2026, 9, 1),
        public_consultation=True,
        consultation_end=date(2026, 9, 30),
    )
    fields.update(overrides)
    return BillSubmission(**fields)


def _act(**overrides: Any) -> ActInfo:
    fields: dict[str, Any] = dict(
        eli="DU/2026/1099",
        display_address="Dz.U. 2026 poz. 1099",
        title="Ustawa z dnia 17 lipca 2026 r.",
        promulgation_date=date(2026, 8, 18),
        entry_into_force=date(2026, 11, 19),
        fetched_at=datetime(2026, 8, 20, tzinfo=UTC),
    )
    fields.update(overrides)
    return ActInfo(**fields)


def test_migrate_is_idempotent(repo: SqliteBillRepository) -> None:
    repo.migrate()
    repo.migrate()

    assert repo.schema_version == SCHEMA_VERSION
    assert repo.get(10, "1") is None


def test_upsert_keeps_status_and_hits_of_a_known_bill(
    repo: SqliteBillRepository, processes_page: list[ProcessSummary], now: datetime
) -> None:
    process = processes_page[0]
    first = repo.upsert_summary(process, now=now)
    repo.set_status(10, process.number, BillStatus.ANALYSIS_PENDING, prefilter_hits=["cudzoziemcy"])

    checked = now + timedelta(minutes=1)
    again = repo.upsert_summary(process, now=checked)

    assert first.status is BillStatus.DISCOVERED
    assert again.status is BillStatus.ANALYSIS_PENDING
    assert again.prefilter_hits == ["cudzoziemcy"]
    assert again.last_checked_at == checked
    assert again == repo.get(10, process.number)


def test_search_matches_casefolded_titles_numbers_and_literal_editorial_names(
    repo: SqliteBillRepository, process_3039: ProcessDetail, now: datetime
) -> None:
    bill = repo.upsert_summary(process_3039.model_copy(update={"title": "Łódź za 100%"}), now=now)
    current = Mnemonic(name="Таймер", language="ru", basis="review", selected_at=now)
    former = current.model_copy(update={"name": "Straße 5_"})
    repo.save_editorial(bill.term, bill.number, Editorial(mnemonic=current, previous=(former,)))

    for query in ("  ŁÓDŹ  ", "%", bill.number, "ТАЙМЕР", "STRASSE 5_"):
        assert [match.number for match in repo.search(query, limit=1)] == [bill.number]
    assert repo.search("STRASSE 5X", limit=1) == []


def test_discovery_cannot_overwrite_the_tracking_closure_baseline(
    request: pytest.FixtureRequest,
    repo: SqliteBillRepository,
    process_3039: ProcessDetail,
    now: datetime,
) -> None:
    repo.upsert_summary(process_3039, now=now)
    closed = date(2026, 9, 10)
    repo.save_observed_closure(10, "3039", closed)

    changed = repo.upsert_summary(
        process_3039.model_copy(update={"closure_date": date(2026, 9, 11)}), now=now
    )
    copy = SqliteBillRepository(":memory:")
    request.addfinalizer(copy.close)
    copy.restore(repo.dump())
    restored = copy.get(10, "3039")

    assert changed.observed_closure_date == closed
    assert changed.summary.closure_date == date(2026, 9, 11)
    assert changed == repo.get(10, "3039")
    assert restored is not None and restored.observed_closure_date == closed


def test_v24_backfills_only_previously_observed_processes(
    request: pytest.FixtureRequest, tmp_path: Path, process_3039: ProcessDetail, now: datetime
) -> None:
    legacy = sqlite3.connect(tmp_path / "v23.db")
    for migration in MIGRATIONS[:23]:
        legacy.executescript(migration)
    closed = date(2026, 5, 29)
    for number, fingerprint in (("2111", "known"), ("2110", None)):
        summary = process_3039.model_copy(update={"number": number, "closure_date": closed})
        legacy.execute(
            "INSERT INTO bills (term, number, title, change_date, closure_date, status,"
            " summary_json, stages_fingerprint, first_seen_at, last_checked_at)"
            " VALUES (10, ?, ?, ?, ?, 'analyzed', ?, ?, ?, ?)",
            (
                number,
                summary.title,
                now.isoformat(),
                closed.isoformat(),
                summary.model_dump_json(),
                fingerprint,
                now.isoformat(),
                now.isoformat(),
            ),
        )
    dump = "\n".join(legacy.iterdump()) + "\nPRAGMA user_version = 23;\n"
    legacy.close()
    repo = SqliteBillRepository(":memory:")
    request.addfinalizer(repo.close)

    repo.restore(dump)
    known, unread = repo.get(10, "2111"), repo.get(10, "2110")

    assert repo.schema_version == SCHEMA_VERSION
    assert known is not None and known.observed_closure_date == closed
    assert unread is not None and unread.observed_closure_date is None


def test_analysed_bill_is_a_publish_candidate_until_its_channel_has_a_row(
    repo: SqliteBillRepository, processes_page: list[ProcessSummary], now: datetime
) -> None:
    for process in processes_page[:3]:
        repo.upsert_summary(process, now=now)
    number = processes_page[0].number
    repo.save_analysis(10, number, FakeLlm().analyze(_context(number)))

    before = repo.list_publish_candidates(CHANNEL, min_score=2, limit=10)
    repo.create_publication(
        _publication(number, PublicationKind.NEW_BILL, now, status=PublicationStatus.SKIPPED)
    )
    after = repo.list_publish_candidates(CHANNEL, min_score=2, limit=10)
    other_channel = repo.list_publish_candidates("other", min_score=2, limit=10)

    assert [c.number for c in before] == [number]
    assert after == []
    assert len(other_channel) == 1


def _context(number: str) -> BillContext:
    return BillContext(
        number=number,
        title="t",
        description=None,
        document_date=None,
        applicant_type=ApplicantType.UNKNOWN,
        text="",
        truncated=False,
        text_source="pdf",
    )


def test_analysis_failures_are_counted_and_the_last_error_kept(
    repo: SqliteBillRepository, processes_page: list[ProcessSummary], now: datetime
) -> None:
    number = processes_page[0].number
    repo.upsert_summary(processes_page[0], now=now)

    repo.record_analysis_failure(10, number, "boom")
    repo.record_analysis_failure(10, number, "boom again")

    bill = repo.get(10, number)
    assert bill is not None, "the test upserted this row above"
    assert (bill.analysis_attempts, bill.status) == (2, BillStatus.ANALYSIS_FAILED)
    assert bill.last_error == "boom again"


def test_an_equal_analysis_in_another_serialisation_keeps_the_queued_reanalysis(
    request: pytest.FixtureRequest, tmp_path: Path, process_3039: ProcessDetail, now: datetime
) -> None:
    path = tmp_path / "state.db"
    repo = SqliteBillRepository(str(path))
    request.addfinalizer(repo.close)
    repo.migrate()
    repo.upsert_summary(process_3039, now=now)
    record = FakeLlm().analyze(_context("3039"))
    repo.save_analysis(10, "3039", record)
    repo.set_status(10, "3039", BillStatus.BATCH_PENDING)
    with (
        closing(sqlite3.connect(path)) as raw,
        raw,
    ):  # a row written by an older release of the model
        raw.execute(
            "UPDATE bills SET analysis_json = ? WHERE number = '3039'",
            (json.dumps(json.loads(record.model_dump_json()), indent=1),),
        )

    repo.save_analysis(10, "3039", record)
    kept = repo.get(10, "3039")
    repo.save_analysis(10, "3039", record.model_copy(update={"input_chars": 1}))
    replaced = repo.get(10, "3039")

    assert kept is not None and replaced is not None, "the test upserted this row above"
    assert (kept.status, kept.analysis_generation) == (BillStatus.BATCH_PENDING, 1)
    assert (replaced.status, replaced.analysis_generation) == (BillStatus.ANALYZED, 2)


def test_reset_puts_the_bill_back_with_a_clean_budget(
    repo: SqliteBillRepository, process_3039: ProcessDetail, now: datetime
) -> None:
    repo.upsert_summary(process_3039, now=now)
    repo.record_analysis_failure(10, "3039", "boom")
    repo.record_analysis_failure(10, "3039", "boom again")

    repo.reset_bill(10, "3039", BillStatus.ANALYSIS_PENDING)

    bill = repo.get(10, "3039")
    assert bill is not None, "the test upserted this row above"
    assert (bill.status, bill.analysis_attempts, bill.last_error) == (
        BillStatus.ANALYSIS_PENDING,
        0,
        None,
    )


def test_card_row_is_unique_per_bill_and_channel(
    repo: SqliteBillRepository, processes_page: list[ProcessSummary], now: datetime
) -> None:
    number = processes_page[0].number
    repo.upsert_summary(processes_page[0], now=now)
    failed = _publication(
        number, PublicationKind.NEW_BILL, now, status=PublicationStatus.FAILED, message_id=None
    )

    first = repo.create_publication(failed)
    second = repo.create_publication(
        failed.model_copy(update={"status": PublicationStatus.PENDING})
    )
    repo.mark_publication(
        first, PublicationStatus.SENT, message_id=42, document_message_ids=[43], sent_at=now
    )

    assert first == second
    stored = repo.get_publication(10, number, PublicationKind.NEW_BILL, CHANNEL)
    assert stored is not None, "the test created this publication above"
    assert (stored.status, stored.message_id, stored.document_message_ids) == (
        PublicationStatus.SENT,
        42,
        [43],
    )


def test_pending_rows_of_a_crashed_run_become_unknown(
    repo: SqliteBillRepository, processes_page: list[ProcessSummary], now: datetime
) -> None:
    number = processes_page[0].number
    repo.upsert_summary(processes_page[0], now=now)
    repo.create_publication(
        _publication(number, PublicationKind.NEW_BILL, now, status=PublicationStatus.PENDING)
    )

    marked = repo.mark_stale_pending_as_unknown(now=now)

    stored = repo.get_publication(10, number, PublicationKind.NEW_BILL, CHANNEL)
    # Named, not just counted: the post is never re-sent, so the run report is the only trace.
    assert marked == [f"{number} new_bill"]
    assert stored is not None and stored.status is PublicationStatus.UNKNOWN


def test_forgetting_a_card_lets_it_be_sent_again(
    repo: SqliteBillRepository, process_3039: ProcessDetail, now: datetime
) -> None:
    repo.upsert_summary(process_3039, now=now)
    _card_sent(repo, "3039", now)

    deleted = repo.delete_publication(10, "3039", PublicationKind.NEW_BILL, CHANNEL)
    deleted_again = repo.delete_publication(10, "3039", PublicationKind.NEW_BILL, CHANNEL)

    assert (deleted, deleted_again) == (1, 0)
    assert repo.get_publication(10, "3039", PublicationKind.NEW_BILL, CHANNEL) is None


def test_agenda_posts_are_unique_per_sitting(
    repo: SqliteBillRepository, process_3039: ProcessDetail, now: datetime
) -> None:
    repo.upsert_summary(process_3039, now=now)

    def post(ref: str) -> int:
        return repo.create_publication(
            _publication(
                "3039",
                PublicationKind.AGENDA,
                now,
                status=PublicationStatus.PENDING,
                message_id=None,
                ref=ref,
            )
        )

    committee = post("ASW/136/2026-09-17")
    plenary = post("sejm/65/2026-09-15")
    committee_again = post("ASW/136/2026-09-17")
    repo.mark_publication(committee, PublicationStatus.SENT, message_id=7, sent_at=now)

    assert committee != plenary
    assert committee_again == committee
    agenda = PublicationKind.AGENDA
    by_ref = repo.get_publication(10, "3039", agenda, CHANNEL, ref="ASW/136/2026-09-17")
    assert by_ref is not None and (by_ref.message_id, by_ref.ref) == (7, "ASW/136/2026-09-17")
    assert repo.get_publication(10, "3039", agenda, CHANNEL, ref="ASW/999/2026-10-01") is None
    latest = repo.get_publication(10, "3039", agenda, CHANNEL)
    assert latest is not None and latest.ref == "sejm/65/2026-09-15"


def test_agenda_items_round_trip(
    repo: SqliteBillRepository, process_3039: ProcessDetail, now: datetime
) -> None:
    repo.upsert_summary(process_3039, now=now)
    items = (
        AgendaItem(kind="sejm", ref="sejm/65/2026-09-15", date=date(2026, 9, 15), text="x"),
        AgendaItem(
            kind="committee",
            ref="ASW/136/2026-09-17",
            date=date(2026, 9, 17),
            committee_code="ASW",
            text="Pierwsze czytanie (druk nr 3039)",
        ),
    )

    repo.save_agenda(10, "3039", items)
    stored = repo.get(10, "3039")
    repo.save_agenda(10, "3039", ())
    cleared = repo.get(10, "3039")

    assert stored is not None and stored.agenda == items
    assert cleared is not None and cleared.agenda == ()


def test_in_force_reminder_row_is_unique_per_bill_and_channel(
    repo: SqliteBillRepository, process_3039: ProcessDetail, now: datetime
) -> None:
    repo.upsert_summary(process_3039, now=now)

    first = repo.create_publication(_publication("3039", PublicationKind.IN_FORCE, now))
    again = repo.create_publication(
        _publication("3039", PublicationKind.IN_FORCE, now, status=PublicationStatus.PENDING)
    )

    assert first == again


def test_status_change_is_stored_once_per_fingerprint(
    repo: SqliteBillRepository, process_3039: ProcessDetail, now: datetime
) -> None:
    repo.upsert_summary(process_3039, now=now)
    change = _change("3039", now, new_stages=list(process_3039.stages[1:]))

    first = repo.add_status_change(change)
    second = repo.add_status_change(change)

    assert first is not None
    assert second is None


def test_amendments_summary_is_stored_with_its_status_change(
    repo: SqliteBillRepository, process_3039: ProcessDetail, now: datetime
) -> None:
    repo.upsert_summary(process_3039, now=now)
    change_id = repo.add_status_change(_change("3039", now))
    assert change_id is not None, "the first change of a bill is new, so it is stored"
    record = AmendmentsRecord(
        amendments=make_amendments(),
        model="m",
        prompt_version="v",
        source_url="https://api.test/prints/2994/2994.pdf",
        source_kind="senate_amendments",
        created_at=now,
        input_tokens=40,
    )
    repo.create_publication(
        _publication(
            "3039",
            PublicationKind.STATUS_UPDATE,
            now,
            status=PublicationStatus.SKIPPED,
            message_id=None,
            status_change_id=change_id,
        )
    )

    repo.save_status_change_amendments(change_id, record)
    held = repo.list_held_status_changes(10, "3039", CHANNEL)

    assert len(held) == 1 and held[0].amendments == record
    released = repo.release_held_status_changes(10, "3039", CHANNEL, message_id=7, sent_at=now)
    assert released == 1 and repo.list_held_status_changes(10, "3039", CHANNEL) == []
    update = repo.get_publication(10, "3039", PublicationKind.STATUS_UPDATE, CHANNEL)
    assert update is not None and (update.status, update.message_id) == (
        PublicationStatus.SENT,
        7,
    )


def test_failed_status_updates_are_listed_for_retry_until_the_attempts_run_out(
    repo: SqliteBillRepository, process_3039: ProcessDetail, now: datetime
) -> None:
    repo.upsert_summary(process_3039, now=now)
    change_id = repo.add_status_change(_change("3039", now, content_changed=True))
    pub_id = repo.create_publication(
        _publication(
            "3039",
            PublicationKind.STATUS_UPDATE,
            now,
            status=PublicationStatus.PENDING,
            message_id=None,
            status_change_id=change_id,
        )
    )

    repo.mark_publication(pub_id, PublicationStatus.FAILED, error="boom")
    listed = repo.list_due_status_changes(CHANNEL, max_attempts=3)
    repo.mark_publication(pub_id, PublicationStatus.FAILED, error="down", count_attempt=False)
    repo.mark_publication(pub_id, PublicationStatus.FAILED, error="down", count_attempt=False)
    after_outages = repo.list_due_status_changes(CHANNEL, max_attempts=3)
    repo.mark_publication(pub_id, PublicationStatus.FAILED, error="boom")
    repo.mark_publication(pub_id, PublicationStatus.FAILED, error="boom")
    exhausted = repo.list_due_status_changes(CHANNEL, max_attempts=3)

    assert [c.id for c in listed] == [change_id]
    assert listed[0].content_changed is True
    assert [c.id for c in after_outages] == [change_id]  # outages are not the post's attempts
    assert exhausted == []
    assert repo.closure_announced(10, "3039") is False


def test_only_bills_with_a_sent_card_are_tracked(
    repo: SqliteBillRepository, process_3039: ProcessDetail, now: datetime
) -> None:
    repo.upsert_summary(process_3039, now=now)
    fingerprint = stage_fingerprint(process_3039.stages)
    repo.save_stages(10, "3039", process_3039.stages, fingerprint)

    before = _tracked(repo, now)
    _card_sent(repo, "3039", now)
    after = repo.list_tracked(
        CHANNEL,
        closed_grace_days=30,
        pending_decision_max_days=1095,
        now=now,
    )

    assert before == []
    assert [b.number for b in after] == ["3039"]
    assert after[0].stages_fingerprint == fingerprint


def test_passed_bills_stay_tracked_until_their_act_applies(
    repo: SqliteBillRepository, process_3039: ProcessDetail
) -> None:
    """Dziennik Ustaw is not the hand-over point; the day the act applies is.

    `_act()` is druk 2699: closed 2026-07-17, promulgated 2026-08-18, in force 2026-11-19. The
    grace window ends 35 days before the act applies, and a bill dropped there is a card that
    stops being re-rendered over the one stretch where it has a fixed date to give the reader.
    """
    closed = process_3039.model_copy(update={"closure_date": date(2026, 7, 17), "passed": True})
    now = datetime(2026, 8, 25, tzinfo=UTC)  # 39 days after closure: past the 30-day grace
    repo.upsert_summary(closed, now=now)
    _card_sent(repo, "3039", now)

    waiting = _tracked(repo, now)
    repo.save_act(10, "3039", _act())
    published = _tracked(repo, now)
    vacatio_over = _tracked(repo, datetime(2026, 11, 19, tzinfo=UTC))

    assert waiting == ["3039"]
    assert published == ["3039"]
    assert vacatio_over == []  # the act applies: the reminder query takes over


def test_a_passed_bill_without_an_act_is_followed_however_quiet_it_goes(
    repo: SqliteBillRepository, process_3039: ProcessDetail
) -> None:
    """Druk 210 of term 9 was answered by the Sejm 182 days after its closure, and a 180-day cap
    dropped it two days before its own override, signature and act."""
    closed = process_3039.model_copy(update={"closure_date": date(2026, 7, 17), "passed": True})
    now = datetime(2027, 3, 1, tzinfo=UTC)  # 226 days, and the Senate can take longer than that
    repo.upsert_summary(closed, now=now)
    _card_sent(repo, "3039", now)

    assert _tracked(repo, now) == ["3039"]
    assert _tracked(repo, datetime(2029, 9, 1, tzinfo=UTC)) == []  # past the three years


def test_a_bill_at_the_tribunal_is_followed_past_the_passed_window(
    repo: SqliteBillRepository, process_3039: ProcessDetail
) -> None:
    """`closure_date` is set at the third reading, long before the President sends the act on;
    dropping the bill at 180 days loses the Dziennik Ustaw notice for good."""
    closed = process_3039.model_copy(update={"closure_date": date(2026, 7, 17), "passed": True})
    now = datetime(2027, 3, 1, tzinfo=UTC)
    repo.upsert_summary(closed, now=now)
    stages = (Stage(stage_type="PresidentToTribunal", stage_name="Wniosek Prezydenta"),)
    repo.save_stages(10, "3039", stages, stage_fingerprint(stages))
    _card_sent(repo, "3039", now)

    assert _tracked(repo, now) == ["3039"]


def test_a_bill_after_a_tribunal_ruling_keeps_waiting_for_its_consequence(
    repo: SqliteBillRepository, process_3039: ProcessDetail
) -> None:
    closed = process_3039.model_copy(update={"closure_date": date(2026, 7, 17), "passed": True})
    now = datetime(2027, 3, 1, tzinfo=UTC)
    repo.upsert_summary(closed, now=now)
    stages = (Stage(stage_type="ConstitutionalTribunalRuling", stage_name="Wyrok TK"),)
    repo.save_stages(10, "3039", stages, stage_fingerprint(stages))
    _card_sent(repo, "3039", now)

    assert _tracked(repo, now) == ["3039"]


def test_an_act_whose_entry_into_force_is_unknown_stays_tracked(
    repo: SqliteBillRepository, process_3039: ProcessDetail
) -> None:
    """Only a later ELI fetch can fill the date in, and nothing else would ever ask."""
    closed = process_3039.model_copy(update={"closure_date": date(2026, 1, 5), "passed": True})
    now = datetime(2027, 3, 1, tzinfo=UTC)
    repo.upsert_summary(closed, now=now)
    repo.save_act(10, "3039", act(entry_into_force=None))
    _card_sent(repo, "3039", now)

    assert _tracked(repo, now) == ["3039"]


def test_list_tracked_filters_by_change_date_but_keeps_passed_bills(
    repo: SqliteBillRepository, process_3039: ProcessDetail, now: datetime
) -> None:
    stale = process_3039.model_copy(update={"change_date": datetime(2026, 9, 1, 10, tzinfo=UTC)})
    fresh = process_3039.model_copy(
        update={"number": "3040", "change_date": datetime(2026, 9, 6, 10, tzinfo=UTC)}
    )
    passed = process_3039.model_copy(
        update={
            "number": "3041",
            "change_date": datetime(2026, 9, 1, 10, tzinfo=UTC),
            "passed": True,
            "closure_date": date(2026, 9, 1),
        }
    )
    for process in (stale, fresh, passed):
        repo.upsert_summary(process, now=now)
        _card_sent(repo, process.number, now)

    def tracked(changed_since: datetime | None) -> list[str]:
        bills = repo.list_tracked(
            CHANNEL,
            closed_grace_days=90,
            pending_decision_max_days=1095,
            now=now,
            changed_since=changed_since,
        )
        return [b.number for b in bills]

    everyone = tracked(None)
    aware = tracked(datetime(2026, 9, 5, tzinfo=UTC))
    naive = tracked(datetime(2026, 9, 5))

    assert everyone == ["3039", "3040", "3041"]
    assert aware == ["3040", "3041"]  # passed without an act: always
    assert naive == ["3040", "3041"]


def test_in_force_reminders_are_due_from_the_day_on_until_reminded(
    repo: SqliteBillRepository, process_3039: ProcessDetail, now: datetime
) -> None:
    repo.upsert_summary(process_3039, now=now)
    _card_sent(repo, "3039", now)
    repo.save_act(10, "3039", _act())  # in force 2026-11-19

    eve = repo.list_due_in_force(CHANNEL, today=date(2026, 11, 18))
    day = repo.list_due_in_force(CHANNEL, today=date(2026, 11, 19))
    repo.create_publication(_publication("3039", PublicationKind.IN_FORCE, now))
    reminded = repo.list_due_in_force(CHANNEL, today=date(2026, 12, 1))

    assert eve == []
    assert [b.number for b in day] == ["3039"] and day[0].act is not None
    assert reminded == []


def test_consultation_reminders_are_due_inside_the_window_only(
    repo: SqliteBillRepository, process_3039: ProcessDetail, now: datetime
) -> None:
    def bill(number: str, end: date | None, *, public: bool = True) -> None:
        repo.upsert_summary(process_3039.model_copy(update={"number": number}), now=now)
        _card_sent(repo, number, now)
        repo.save_submission(
            10, number, _submission(number, public_consultation=public, consultation_end=end)
        )

    bill("1", date(2026, 9, 10))  # last day: due
    bill("2", date(2026, 9, 13))  # exactly days_before ahead: due
    bill("3", date(2026, 9, 14))  # one day too early
    bill("4", date(2026, 9, 9))  # already over
    bill("5", date(2026, 9, 11), public=False)  # no public consultation
    bill("6", None)
    project = rcl_project(
        consultation=RCL_CONSULTATION.model_copy(update={"deadline": today_plus(2)})
    )
    repo.upsert_summary(process_summary(project, term=10), now=now)
    _card_sent(repo, RCL, now)
    repo.save_rcl(10, RCL, project)  # a government project consulted on RCL: due as well
    today = date(2026, 9, 10)

    due = repo.list_due_consultations(CHANNEL, today=today, days_before=3)
    repo.create_publication(_publication("1", PublicationKind.CONSULTATION_DEADLINE, now))
    after_reminder = repo.list_due_consultations(CHANNEL, today=today, days_before=3)
    other_channel = repo.list_due_consultations("other", today=today, days_before=3)

    assert [b.number for b in due] == ["1", RCL, "2"]
    assert [b.number for b in after_reminder] == [RCL, "2"]
    assert other_channel == []


def today_plus(days: int) -> date:
    return date(2026, 9, 10) + timedelta(days=days)


def test_rcl_project_round_trips_and_is_found_by_its_numbers(
    repo: SqliteBillRepository, now: datetime
) -> None:
    project = rcl_project(rm_number="RM-0610-139-26")
    repo.upsert_summary(process_summary(project, term=10), now=now)

    repo.save_rcl(10, RCL, project)

    stored = repo.get(10, RCL)
    assert stored is not None and stored.rcl == project and stored.is_rcl
    assert (
        stored.consultation is not None and stored.consultation.email == "dep.prawny@mswia.gov.pl"
    )
    by_rm = repo.find_by_rm_number("RM-0610-139-26")
    by_wykaz = repo.find_by_wykaz_number("UC164")
    assert by_rm is not None and by_rm.number == RCL
    assert by_wykaz is not None and by_wykaz.number == RCL
    assert repo.find_by_rm_number("RM-0610-1-26") is None


def test_missing_consultation_query_ignores_non_rcl_bills_and_favours_the_stalest(
    repo: SqliteBillRepository, process_3039: ProcessDetail, now: datetime
) -> None:
    """A stale RCL row must survive a crowd of newer, unrelated bills: ordering alone is not
    enough to rule out a non-RCL bill, since `json_extract(NULL, …)` is NULL too."""
    stale = rcl_project(modified=date(2020, 6, 1), consultation=None)
    number = repo.upsert_summary(process_summary(stale, term=10), now=now).number
    repo.save_rcl(10, number, stale)
    repo.set_status(10, number, BillStatus.ANALYZED)
    for i in range(10):  # older than the RCL row and far more numerous than the limit below
        crowd = process_3039.model_copy(
            update={"number": str(3040 + i), "change_date": datetime(2019, 1, 1, tzinfo=UTC)}
        )
        repo.upsert_summary(crowd, now=now)
        repo.set_status(10, crowd.number, BillStatus.ANALYZED)

    missing = repo.list_rcl_missing_consultation(limit=3)

    assert [b.number for b in missing] == [number]


def test_bills_awaiting_consultation_results(
    repo: SqliteBillRepository, process_3039: ProcessDetail, now: datetime
) -> None:
    def bill(number: str, *, public: bool, results: bool, card: bool = True) -> None:
        repo.upsert_summary(process_3039.model_copy(update={"number": number}), now=now)
        if card:
            _card_sent(repo, number, now)
        repo.save_submission(
            10,
            number,
            _submission(
                number,
                public_consultation=public,
                consultation_end=date(2026, 9, 30) if public else None,
                consultation_results=results,
            ),
        )

    bill("1", public=True, results=False)  # awaiting
    bill("2", public=True, results=True)  # already published
    bill("3", public=False, results=False)  # no consultation
    bill("4", public=True, results=False, card=False)  # never posted: nothing to reply under
    repo.upsert_summary(process_3039.model_copy(update={"number": "5"}), now=now)  # no /bills row

    awaiting = repo.list_awaiting_consultation_results(CHANNEL)
    other_channel = repo.list_awaiting_consultation_results("other")

    assert [b.number for b in awaiting] == ["1"]
    assert other_channel == []


def test_watermark_is_the_last_run_whose_discovery_completed(
    repo: SqliteBillRepository, now: datetime
) -> None:
    report = RunReport(started_at=now, since=now, mode=RunMode.RUN, finished_at=now)
    run_id = repo.start_run(report)

    report.errors.append("publishing: 1 publication(s) failed")
    repo.finish_run(run_id, report)
    before_discovery_ok = repo.last_discovery_started_at()
    report.discovery_ok = True
    repo.finish_run(run_id, report)
    after = repo.last_discovery_started_at()

    assert before_discovery_ok is None  # errors after discovery do not hold the watermark back
    assert after == now


def test_dry_run_transaction_rolls_back(
    repo: SqliteBillRepository, processes_page: list[ProcessSummary], now: datetime
) -> None:
    repo.begin()
    repo.upsert_summary(processes_page[0], now=now)

    repo.rollback()

    assert repo.get(10, processes_page[0].number) is None


def test_dump_restores_rows_indexes_and_the_schema_version(
    request: pytest.FixtureRequest,
    repo: SqliteBillRepository,
    process_3039: ProcessDetail,
    now: datetime,
) -> None:
    repo.upsert_summary(process_3039, now=now)
    change_id = repo.add_status_change(_change("3039", now))
    _card_sent(repo, "3039", now)
    repo.create_publication(
        _publication(
            "3039", PublicationKind.STATUS_UPDATE, now, message_id=2, status_change_id=change_id
        )
    )
    report = RunReport(
        started_at=now, since=now, mode=RunMode.RUN, finished_at=now, discovery_ok=True
    )
    repo.finish_run(repo.start_run(report), report)

    script = repo.dump()
    fresh = SqliteBillRepository(":memory:")
    request.addfinalizer(fresh.close)
    fresh.migrate()  # a pre-existing schema must be replaced, not merged
    fresh.restore(script)

    assert script.rstrip().endswith(f"PRAGMA user_version = {SCHEMA_VERSION};")
    assert fresh.schema_version == SCHEMA_VERSION
    assert fresh.get(10, "3039") is not None
    assert fresh.last_discovery_started_at() == now
    card = fresh.get_publication(10, "3039", PublicationKind.NEW_BILL, CHANNEL)
    update = fresh.get_publication(10, "3039", PublicationKind.STATUS_UPDATE, CHANNEL)
    assert card is not None and card.message_id == 1
    assert update is not None and update.status_change_id == change_id
    assert fresh.add_status_change(_change("3039", now)) is None  # unique index restored too


def test_restore_compacts_legacy_json_without_changing_bill_or_fingerprint(
    repo: SqliteBillRepository, process_3039: ProcessDetail, now: datetime
) -> None:
    repo.upsert_summary(process_3039, now=now)
    repo.save_stages(10, "3039", process_3039.stages, stage_fingerprint(process_3039.stages))
    before = repo.get(10, "3039")
    legacy = sqlite3.connect(":memory:")
    legacy.executescript(repo.dump())
    legacy.execute("UPDATE bills SET summary_json = ?", (process_3039.model_dump_json(),))
    legacy_dump = "\n".join(legacy.iterdump()) + f"\nPRAGMA user_version = {SCHEMA_VERSION};\n"
    legacy.close()

    repo.restore(legacy_dump)

    assert repo.get(10, "3039") == before
    assert len(repo.dump()) < len(legacy_dump)
    restored = SqliteBillRepository(":memory:")
    restored.restore(repo.dump())
    assert restored.get(10, "3039") == before
    assert restored.dump() == repo.dump()
    restored.close()


def test_a_dump_that_does_not_replay_leaves_the_database_as_it_was(
    repo: SqliteBillRepository, process_3039: ProcessDetail, now: datetime
) -> None:
    repo.upsert_summary(process_3039, now=now)
    truncated = repo.dump()[: len(repo.dump()) // 2]

    with pytest.raises(sqlite3.Error):
        repo.restore(truncated)

    assert repo.get(10, "3039") is not None
    assert repo.schema_version == SCHEMA_VERSION


def test_a_rollback_sqlite_refuses_does_not_leave_the_next_one_pretending(
    repo: SqliteBillRepository, process_3039: ProcessDetail, now: datetime
) -> None:
    """`executescript` commits whatever is open, so the dry run's rollback can find nothing to
    roll back. If the repository still believes it is in one, the next dry run writes for real."""
    repo.begin()
    repo.restore(repo.dump())
    repo.rollback()

    repo.begin()
    repo.upsert_summary(process_3039, now=now)
    repo.rollback()

    assert repo.get(10, "3039") is None


def test_restore_revives_only_rpw_files_skipped_on_404(
    request: pytest.FixtureRequest, tmp_path: Path, process_3039: ProcessDetail, now: datetime
) -> None:
    path = tmp_path / "v43.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        for migration in MIGRATIONS[:43]:
            conn.executescript(migration)
        conn.execute("PRAGMA user_version = 43")
    legacy = SqliteBillRepository(path)
    cases = (
        ("RPW/1/2026", BillStatus.SKIPPED_TEXT_PREFILTER, "HTTP 404", True),
        ("RPW/2/2026", BillStatus.SKIPPED_TEXT_PREFILTER, "HTTP 403", False),
        ("RPW/3/2026", BillStatus.SKIPPED_PREFILTER, "HTTP 404", False),
        ("4100", BillStatus.SKIPPED_TEXT_PREFILTER, "HTTP 404", False),
        ("RPW/4/2026", BillStatus.SKIPPED_TEXT_PREFILTER, "no keyword hits", False),
    )
    for number, status, error, _ in cases:
        legacy.upsert_summary(process_3039.model_copy(update={"number": number}), now=now)
        reason = f"text prefilter: OrkaUnreachableError: GET https://orka.test/file.pdf: {error}"
        legacy.set_status(10, number, status, reason=reason)
    script = legacy.dump()
    legacy.close()
    current = SqliteBillRepository(":memory:")
    request.addfinalizer(current.close)

    current.restore(script)

    assert current.schema_version == SCHEMA_VERSION
    for number, status, error, revived in cases:
        bill = current.get(10, number)
        assert bill is not None
        assert bill.status is (BillStatus.TEXT_PREFILTER_PENDING if revived else status)
        assert bill.last_error is not None and bill.last_error.endswith(error)
        assert bill.analysis_attempts == 0


def test_restore_of_a_v1_dump_applies_every_later_migration(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    legacy = sqlite3.connect(tmp_path / "v1.db")
    legacy.executescript(f"BEGIN;{MIGRATIONS[0]}PRAGMA user_version = 1;COMMIT;")
    legacy.execute(
        "INSERT INTO runs (started_at, since, mode, ok) VALUES ('2026-09-01T05:00:00+00:00',"
        " '2026-08-31T05:00:00+00:00', 'run', 1)"
    )
    reason = "text prefilter: OrkaUnreachableError: GET https://orka.test/file.pdf: HTTP 404"
    legacy.execute(
        "INSERT INTO bills (term, number, title, change_date, status, summary_json, last_error,"
        " first_seen_at, last_checked_at) VALUES (10, 'RPW/1/2026', 't', '2026-09-01',"
        " 'skipped_text_prefilter', ?, ?, '2026-09-01', '2026-09-01')",
        (
            json.dumps(
                {
                    "term": 10,
                    "number": "RPW/1/2026",
                    "title": "t",
                    "document_type": "projekt ustawy",
                    "change_date": "2026-09-01T00:00:00Z",
                }
            ),
            reason,
        ),
    )
    legacy.execute(
        "INSERT INTO publications"
        " (id, term, number, kind, status, channel_id, message_id, created_at, sent_at)"
        " VALUES (1, 10, 'RPW/1/2026', 'status_update', 'sent', '@legacy', 7,"
        " '2026-09-01T05:00:00+00:00', '2026-09-01T05:00:01+00:00')"
    )
    legacy.execute(
        "INSERT INTO bills (term, number, title, change_date, status, summary_json, last_error,"
        " first_seen_at, last_checked_at) VALUES (10, 'RCL/12418201', 't', '2026-12-22',"
        " 'document_unsupported', ?, ?, '2026-12-22', '2026-12-22')",
        (
            json.dumps(
                {
                    "term": 10,
                    "number": "RCL/12418201",
                    "title": "t",
                    "document_type": "projekt ustawy",
                    "change_date": "2026-12-22T00:00:00Z",
                }
            ),
            "text prefilter: unsupported: https://legislacja.rcl.gov.pl/docs//2/"
            "12418201/13247307/13247308/dokument814652.docx: no readable body",
        ),
    )
    legacy_dump = "\n".join(legacy.iterdump()) + "\n"  # the v1 release wrote no version line
    legacy.close()
    repo = SqliteBillRepository(tmp_path / "current.db")
    request.addfinalizer(repo.close)
    repo.migrate()

    repo.restore(legacy_dump)

    assert "user_version" not in legacy_dump
    assert repo.schema_version == SCHEMA_VERSION
    with closing(sqlite3.connect(tmp_path / "current.db")) as schema, schema:
        bill_column = next(
            row
            for row in schema.execute("PRAGMA table_info(content_versions)")
            if row[1] == "bill_snapshot_id"
        )
        assert bill_column[3] == 0
        assert not schema.execute("SELECT 1 FROM retired_stage_anchors").fetchall()
        assert not schema.execute("SELECT 1 FROM retired_card_roots").fetchall()
        assert not schema.execute("SELECT 1 FROM government_owner_moves").fetchall()
        assert not schema.execute("SELECT 1 FROM primary_claim_technical_receipts").fetchall()
        assert not schema.execute("PRAGMA foreign_key_check").fetchall()
        command_columns = {row[1] for row in schema.execute("PRAGMA table_info(commands)")}
        assert {"incoming_json", "work_json", "rendered_reply"} <= command_columns
    revived = repo.get(10, "RPW/1/2026")
    assert revived is not None and revived.status is BillStatus.TEXT_PREFILTER_PENDING
    publication = repo.publication_by_id(1)
    assert publication is not None and publication.telegram_chat_id is None
    assert publication.channel_id == "@legacy" and publication.message_id == 7
    assert "telegram_chat_id" not in publication.model_dump_json()
    assert revived.last_error == reason
    assert revived.rcl is None
    challenged = repo.get(10, "RCL/12418201")
    assert challenged is not None and challenged.status is BillStatus.TEXT_PREFILTER_PENDING
    assert repo.last_discovery_started_at() is not None  # v2 backfill: ok -> discovery_ok
    assert list(repo.iter_physical_captures()) == []
    assert repo.get_physical_metadata("a" * 64) is None
    with closing(sqlite3.connect(tmp_path / "current.db")) as conn, conn:
        publications = {r[1] for r in conn.execute("PRAGMA table_info(publications)")}
        bills = {r[1] for r in conn.execute("PRAGMA table_info(bills)")}
        changes = {r[1] for r in conn.execute("PRAGMA table_info(status_changes)")}
        digest_links = {r[1] for r in conn.execute("PRAGMA table_info(digest_event_links)")}
        rcl_uses = {r[1] for r in conn.execute("PRAGMA table_info(rcl_letter_uses)")}
        senate = {r[1] for r in conn.execute("PRAGMA table_info(senate_inspections)")}
        amendment_inputs = {
            r[1] for r in conn.execute("PRAGMA table_info(amendment_input_snapshots)")
        }
        assert conn.execute("SELECT count(*) FROM amendment_input_snapshots").fetchone() == (0,)
        indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert digest_links == {"source_publication_id", "owner_publication_id"}
    assert amendment_inputs == {
        "snapshot_id",
        "profile",
        "question_sha256",
        "question_json",
        "text_sha256",
    }
    assert {"use_id", "project_id", "stage_id", "letter_id", "record_json"} <= rcl_uses
    assert "ix_rcl_letter_uses_owner" in indexes
    assert {"inspection_id", "owner_term", "owner_number", "record_json"} <= senate
    assert "ix_senate_inspections_owner" in indexes
    assert "decision_changed" in changes
    assert {
        "attempts",
        "ref",
        "rendered_sha256",
        "delivery_json",
        "attention_json",
        "telegram_chat_id",
    } <= publications
    assert {
        "submission_json",
        "linked_number",
        "act_json",
        "entry_into_force",
        "agenda_json",
        "rcl_json",
        "discontinued_at",
        "linked_wykaz_number",
        "wykaz_json",  # v15
        "supplements_json",  # v18
        "joint_json",  # v20
        "observed_closure_date",  # v24
        "observed_process_json",
        "analysis_generation",
        "ready_analysis_json",
        "senate_json",  # v31
        "awaiting_batch_since",  # v32
        "observation_mode",  # v35
        "observation_basis",
        "editorial_json",
        "consultation_review_json",
        "act_application_review_json",
        "review_work_json",  # v36
    } <= bills
    assert {
        "ux_pub_once_per_kind",
        "ux_pub_consultation",
        "ux_pub_consultation_results",
        "ux_pub_agenda",
        "ux_pub_hearing",
        "ux_pub_joint",  # v12
        "ux_pub_decision",  # v17
        "ux_pub_agenda_cancelled",  # v19
        "ux_pub_amendments_revision",
        "ux_result_application_generation",
        "ux_result_application_target",
    } <= indexes
    with closing(sqlite3.connect(tmp_path / "current.db")) as conn, conn:
        changes = {r[1] for r in conn.execute("PRAGMA table_info(status_changes)")}
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        commands = {r[1] for r in conn.execute("PRAGMA table_info(commands)")}
        batch_items = {r[1] for r in conn.execute("PRAGMA table_info(llm_batch_items)")}
        batches = {r[1] for r in conn.execute("PRAGMA table_info(llm_batches)")}
        memo = {r[1] for r in conn.execute("PRAGMA table_info(analysis_memo)")}
        change_ref = next(
            row
            for row in conn.execute("PRAGMA table_info(content_versions)")
            if row[1] == "change_snapshot_id"
        )
        assert change_ref[3] == 0
    assert "amendments_json" in changes  # v11
    assert "supplements_json" in changes  # v18
    assert "consultation_opened" in changes
    assert "previous_deadline" in changes
    assert "analysis_memo" in tables
    assert {"computation_results", "result_applications", "result_applicability"} <= tables
    assert not repo.list_computation_results(10, "RPW/1/2026")
    assert not repo.list_result_applications(10, "RPW/1/2026")
    assert not repo.list_applicability_observations(10, "RPW/1/2026")
    assert {"document_selections", "source_observations"} <= tables
    assert not repo.list_source_observations(10, "RPW/1/2026")
    assert {"artifacts", "selection_artifacts", "artifact_reads"} <= tables
    assert {"content_snapshots", "content_versions", "publication_content"} <= tables
    assert {"extraction_results", "selection_extractions"} <= tables
    assert {"document_editions", "selection_editions"} <= tables
    assert {"candidate_disposition_traces", "source_candidate_traces"} <= tables
    assert {"legacy_result_values", "legacy_result_occurrences", "legacy_result_imports"} <= tables
    assert "legacy_analysis_bodies" in tables
    assert not repo.list_legacy_result_occurrences(10, "RPW/1/2026")
    assert repo.get_selection_edition("selection-v1:" + "a" * 64) is None
    assert not repo.list_candidate_disposition_traces("source-observation-v1:" + "a" * 64)
    assert repo.get_document_edition("edition-v1:" + "a" * 64) is None
    assert not repo.list_selection_extractions("selection-v1:" + "a" * 64)
    assert not repo.list_content_versions(1)
    assert not repo.list_artifact_reads()
    assert repo.get_artifact_metadata("a" * 64) is None
    assert not repo.list_selection_artifacts("selection-v1:" + "a" * 64)
    assert {"term", "number", "last_used_at"} <= memo
    assert "ix_analysis_memo_retention" in indexes
    assert "commands" in tables  # v13
    assert {"delivery_resolutions", "publication_sequence"} <= tables
    assert "executed_at" in commands  # v14
    assert "rcl_wykaz_numbers" in tables  # v22
    assert {"llm_batches", "llm_batch_items"} <= tables  # v26
    assert "llm_batch_intents" in tables  # v27
    assert {"result_json", "accounted_at"} <= batch_items
    assert "forgotten_at" in batches  # v30
    assert "source_checks" in tables  # v35
    assert "document_work" in tables
    assert repo.list_document_work(due=datetime(2026, 10, 17, tzinfo=UTC)) == []
    assert "delivery_alerts" in tables  # v38
    assert repo.get_delivery_alert(CHANNEL) is None
    notice = DeliveryAlert(
        channel_id=CHANNEL,
        fingerprint="initial",
        notified_at=datetime(2026, 9, 7, 6, 0, tzinfo=UTC),
    )
    repo.save_delivery_alert(notice)
    repo.restore(repo.dump())
    assert repo.get_delivery_alert(CHANNEL) == notice
    # v9: the flag is stored, so a retried post renders the same message
    when = datetime(2026, 9, 7, 6, 0, tzinfo=UTC)
    assert repo.add_status_change(_change("1", when, discontinued=True)) is not None


def test_a_skipped_rcl_project_keeps_only_its_skeleton(
    repo: SqliteBillRepository, now: datetime
) -> None:
    kept = _rcl_row(repo, now)
    skipped = _rcl_row(repo, now, id=RCL_ID + 1)

    repo.set_status(10, kept, BillStatus.ANALYSIS_PENDING, prefilter_hits=["cudzoziemcy"])
    repo.set_status(10, skipped, BillStatus.SKIPPED_TEXT_PREFILTER, prefilter_hits=[])

    full, slim = repo.get(10, kept), repo.get(10, skipped)
    assert full is not None and full.rcl is not None and full.rcl.text_documents() != {}
    assert slim is not None and slim.rcl is not None and slim.rcl.text_documents() == {}
    assert len(slim.rcl.stages) == len(full.rcl.stages)  # the timeline stays
    assert slim.rcl.consultation == full.rcl.consultation


def test_old_run_records_are_pruned_and_the_watermark_survives(
    repo: SqliteBillRepository, now: datetime
) -> None:
    for days_ago in (120, 100, 5):
        started = now - timedelta(days=days_ago)
        report = RunReport(started_at=started, since=started, mode=RunMode.RUN, discovery_ok=True)
        repo.finish_run(repo.start_run(report), report)

    pruned = repo.prune_runs(before=now - timedelta(days=90))

    assert pruned == 2
    assert repo.last_discovery_started_at() == now - timedelta(days=5)


def _rcl_row(repo: SqliteBillRepository, now: datetime, **fields: Any) -> str:
    project = rcl_project(**fields)
    number = repo.upsert_summary(process_summary(project, term=10), now=now).number
    repo.save_rcl(10, number, project)
    return number


def _wykaz_row(repo: SqliteBillRepository, now: datetime, **fields: Any) -> str:
    entry = wykaz_entry(**fields)
    number = repo.upsert_summary(wykaz_summary(entry, term=10), now=now).number
    repo.save_wykaz(10, number, entry)
    return number


def test_a_register_entry_is_stored_and_found_by_its_number(
    repo: SqliteBillRepository, now: datetime
) -> None:
    number = _wykaz_row(repo, now)

    found = repo.find_wykaz(number)

    assert number == "WPL/UD408"
    assert found is not None and found.wykaz is not None, "the test stored this entry above"
    assert (found.wykaz.number, found.wykaz.organ) == ("UD408", "MSWiA")
    assert repo.find_wykaz("WPL/UD999") is None


def test_the_end_of_a_term_leaves_the_governments_own_rows_alone(
    repo: SqliteBillRepository, now: datetime
) -> None:
    entry = _wykaz_row(repo, now)
    _card_sent(repo, entry, now)

    unfinished = repo.list_unfinished_published(10, CHANNEL)
    marked = repo.discontinue_unfinished(10, at=now)
    moved = repo.move_government_rows(10, 11)

    # The wykaz is the Council of Ministers': a new Sejm does not end what it plans.
    assert (unfinished, marked) == ([], 0)
    assert moved == 1
    carried = repo.get(11, entry)
    assert carried is not None and carried.wykaz is not None, "move_government_rows moved one row"
    assert repo.get_publication(11, entry, PublicationKind.NEW_BILL, CHANNEL) is not None


def test_checks_move_with_the_governments_rows(repo: SqliteBillRepository, now: datetime) -> None:
    entry = _wykaz_row(repo, now)
    repo.record_check(10, entry, CheckAspect.PROCESS, at=now, ok=True)

    repo.move_government_rows(10, 11)

    assert repo.source_checks(10, entry) == {}
    assert repo.source_checks(11, entry)[CheckAspect.PROCESS].last_success_at == now


def test_an_old_row_has_unknown_observation_and_no_checks(
    repo: SqliteBillRepository, process_3039: ProcessDetail, now: datetime
) -> None:
    bill = repo.upsert_summary(process_3039, now=now)

    assert (bill.observation_mode, bill.observation_basis) == (None, None)
    assert repo.source_checks(bill.term, bill.number) == {}
    repo.set_observation(
        bill.term, bill.number, ObservationMode.METADATA, ObservationBasis.NOT_RELEVANT
    )
    stored = repo.get(bill.term, bill.number)
    assert stored is not None and stored.observation_mode == ObservationMode.METADATA
    assert stored.observation_basis == ObservationBasis.NOT_RELEVANT


def test_checks_keep_success_failures_and_outages_apart(
    repo: SqliteBillRepository, now: datetime
) -> None:
    later = now + timedelta(hours=40)
    repo.record_check(10, "1", CheckAspect.ACT, at=now, ok=True)
    repo.record_check(10, "1", CheckAspect.ACT, at=later, ok=False, outage=True)
    outage = repo.source_checks(10, "1")[CheckAspect.ACT]
    repo.record_check(10, "1", CheckAspect.ACT, at=later, ok=False)
    repo.record_check(10, "1", CheckAspect.ACT, at=later, ok=False)
    failing = repo.source_checks(10, "1")[CheckAspect.ACT]
    repo.record_check(10, "1", CheckAspect.ACT, at=later, ok=True)
    fresh = repo.source_checks(10, "1")[CheckAspect.ACT]

    assert (outage.last_success_at, outage.failures) == (now, 0)
    assert outage.freshness(later) == Freshness.OUTAGE
    assert failing.failures == 2 and failing.last_attempt_at == later
    assert (fresh.failures, fresh.last_success_at) == (0, later)
    assert fresh.freshness(later) == Freshness.FRESH
    assert repo.source_checks(10, "1").keys() == {CheckAspect.ACT}


def test_freshness_is_unknown_without_a_success_and_stale_after_36_hours(now: datetime) -> None:
    never = SourceCheck(aspect=CheckAspect.TEXT, last_attempt_at=now, failures=3)
    old = SourceCheck(aspect=CheckAspect.TEXT, last_success_at=now)

    assert never.freshness(now) == Freshness.UNKNOWN
    assert old.freshness(now + timedelta(hours=36)) == Freshness.FRESH
    assert old.freshness(now + timedelta(hours=37)) == Freshness.STALE
    failing = old.model_copy(update={"failures": 1})
    assert failing.freshness(now + timedelta(hours=37)) == Freshness.FAILING


def test_known_terms_lists_every_term_with_bills(
    repo: SqliteBillRepository, process_3039: ProcessDetail, now: datetime
) -> None:
    assert repo.known_terms() == []

    repo.upsert_summary(process_3039.model_copy(update={"term": 11}), now=now)
    repo.upsert_summary(process_3039, now=now)

    assert repo.known_terms() == [10, 11]


def test_rcl_projects_waiting_for_their_druk_move_to_the_new_term_with_their_posts(
    repo: SqliteBillRepository, now: datetime
) -> None:
    waiting = _rcl_row(repo, now)
    _card_sent(repo, waiting, now)
    repo.add_status_change(_change(waiting, now, closure_detected=True))
    joined = _rcl_row(repo, now, id=RCL_ID + 1, print_number="3100")

    moved = repo.move_government_rows(10, 11)

    assert moved == 1
    carried = repo.get(11, waiting)
    assert repo.get(10, waiting) is None and carried is not None
    assert (carried.term, carried.summary.term, carried.rcl is not None) == (11, 11, True)
    assert repo.get_publication(11, waiting, PublicationKind.NEW_BILL, CHANNEL) is not None
    assert repo.closure_announced(11, waiting) and not repo.closure_announced(10, waiting)
    assert repo.get(10, joined) is not None  # already joined to its druk: stays with it
    assert repo.move_government_rows(10, 11) == 0


def test_unfinished_bills_of_a_term_lapse_and_leave_every_listing(
    repo: SqliteBillRepository, process_3039: ProcessDetail, now: datetime
) -> None:
    repo.upsert_summary(process_3039, now=now)  # in committee, published
    _card_sent(repo, "3039", now)
    passed = process_3039.model_copy(
        update={"number": "3040", "closure_date": now.date(), "passed": True}
    )
    repo.upsert_summary(passed, now=now)  # passed by the Sejm, waiting for the act
    _card_sent(repo, "3040", now)
    repo.upsert_summary(process_3039.model_copy(update={"number": "3050"}), now=now)
    repo.set_status(10, "3050", BillStatus.ANALYSIS_PENDING)  # never published

    unfinished = repo.list_unfinished_published(10, CHANNEL)
    marked = repo.discontinue_unfinished(10, at=now)
    lapsed = repo.get(10, "3039")

    assert [b.number for b in unfinished] == ["3039"]
    assert marked == 2  # 3039 and the unpublished 3050; the passed 3040 goes on
    assert lapsed is not None and lapsed.discontinued_at == now
    assert _tracked(repo, now) == ["3040"]
    assert repo.list_by_status([BillStatus.ANALYSIS_PENDING], limit=10) == []
    assert repo.list_unfinished_published(10, CHANNEL) == []
    assert repo.discontinue_unfinished(10, at=now) == 0


def _command(update_id: int, now: datetime, text: str = "/analyze 3039") -> IncomingCommand:
    return IncomingCommand(
        update_id=update_id, chat_id="-100", message_id=update_id + 10, text=text, received_at=now
    )


def test_a_command_is_recorded_once_and_marked_executed_then_handled(
    repo: SqliteBillRepository, now: datetime
) -> None:
    first = repo.record_command(_command(5, now))
    recorded = repo.command_state(5)
    repo.mark_command_executed(5, outcome="3039 analysed (message 101)", at=now)
    executed = repo.command_state(5)
    repo.mark_command_handled(5, reply="3039 analysed (message 101)", at=now)
    again = repo.record_command(_command(5, now))

    assert first and not again  # the same Telegram update is never a second command
    assert recorded is not None and (recorded.executed_at, recorded.handled_at) == (None, None)
    assert executed is not None and executed.executed_at == now and executed.handled_at is None
    assert executed.reply == "3039 analysed (message 101)"  # what an unanswered command did
    handled = repo.command_state(5)
    assert handled is not None and handled.handled_at == now
    assert repo.command_state(6) is None  # unknown updates have no state


def test_a_v1_dump_keeps_its_rows_and_their_values_through_every_migration(
    request: pytest.FixtureRequest, tmp_path: Path, process_3039: ProcessDetail, now: datetime
) -> None:
    """The schema test above proves the columns arrive; this one proves the rows do.

    `MIGRATIONS` is allowed to rebuild a table — SQLite cannot change a column's type or its
    constraints any other way — and a rebuild that drops the `INSERT … SELECT` loses the state
    branch. The columns would still be there, so only reading the rows back can tell.
    """
    analysis = AnalysisRecord(
        analysis=FakeLlm().default,
        model="claude-opus-5",
        prompt_version="2026-01-v1",
        input_chars=12_345,
        truncated=True,
        text_source="pdf",
        created_at=now,
    )
    legacy = sqlite3.connect(tmp_path / "v1.db")
    legacy.executescript(f"BEGIN;{MIGRATIONS[0]}PRAGMA user_version = 1;COMMIT;")
    legacy.execute(
        "INSERT INTO bills (term, number, title, change_date, status, prefilter_hits,"
        " summary_json, analysis_json, analysis_attempts, last_error, first_seen_at,"
        " last_checked_at) VALUES (10, '3039', ?, ?, 'analyzed', ?, ?, ?, 2, 'boom', ?, ?)",
        (
            process_3039.title,
            process_3039.change_date.isoformat(),
            '["cudzoziemcy"]',
            process_3039.model_dump_json(),
            analysis.model_dump_json(),
            now.isoformat(),
            now.isoformat(),
        ),
    )
    legacy.execute(
        "INSERT INTO status_changes (id, term, number, old_fingerprint, new_fingerprint,"
        " new_stages_json, closure_detected, passed, detected_at)"
        " VALUES (7, 10, '3039', 'a', 'b', '[]', 0, NULL, ?)",
        (now.isoformat(),),
    )
    legacy.execute(
        "INSERT INTO publications (term, number, kind, status, channel_id, message_id,"
        " created_at, sent_at) VALUES (10, '3039', 'new_bill', 'sent', ?, 4242, ?, ?)",
        (CHANNEL, now.isoformat(), now.isoformat()),
    )
    dump = "\n".join(legacy.iterdump()) + "\n"
    legacy.close()
    repo = SqliteBillRepository(tmp_path / "current.db")
    request.addfinalizer(repo.close)
    repo.migrate()

    repo.restore(dump)

    bill = repo.get(10, "3039")
    assert bill is not None, "the legacy dump carries druk 3039"
    assert (bill.status, bill.analysis_attempts, bill.last_error) == (
        BillStatus.ANALYZED,
        2,
        "boom",
    )
    assert bill.prefilter_hits == ["cudzoziemcy"]
    assert bill.summary.title == process_3039.title
    assert bill.commission_review is None
    assert bill.committee_documents is None
    record = bill.analysis
    assert record is not None, "the legacy dump carries the analysis of druk 3039"
    assert (record.model, record.input_chars, record.truncated) == ("claude-opus-5", 12_345, True)
    assert record.analysis.score == FakeLlm().default.score
    card = repo.get_publication(10, "3039", PublicationKind.NEW_BILL, CHANNEL)
    assert card is not None and card.message_id == 4242
    assert card.status is PublicationStatus.SENT


def test_restore_of_a_dump_that_still_says_skipped_joint(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    processes_page: list[ProcessSummary],
    now: datetime,
) -> None:
    """The status is gone with the rule that set it, and `BillStatus` would refuse the word: a
    dump written before 2026-09-14 has to come back as a bill in the queue, not as an error."""
    source = SqliteBillRepository(tmp_path / "old.db")
    source.migrate()
    process = processes_page[0]
    source.upsert_summary(process, now=now)
    with closing(sqlite3.connect(tmp_path / "old.db")) as conn, conn:
        conn.execute("UPDATE bills SET status = 'skipped_joint', analysis_attempts = 2")
        dump = dump_at_version(conn, version=20)
    source.close()
    repo = SqliteBillRepository(tmp_path / "current.db")
    request.addfinalizer(repo.close)
    repo.migrate()

    repo.restore(dump)

    restored = repo.get(process.term, process.number)
    assert restored is not None, "the dump carries the row the test stored"
    assert (restored.status, restored.analysis_attempts) == (BillStatus.ANALYSIS_PENDING, 0)


def test_the_posts_of_a_week_are_the_sent_ones_inside_its_window(
    request: pytest.FixtureRequest, now: datetime
) -> None:
    """What the digest reads: `sent` rows alone, and the window's end is not in it."""
    repo = SqliteBillRepository(":memory:")
    request.addfinalizer(repo.close)
    repo.migrate()
    monday = datetime(2026, 9, 7, 0, 0, tzinfo=UTC)
    for number, when, status in (
        ("3038", monday - timedelta(seconds=1), PublicationStatus.SENT),  # the week before
        ("3039", monday, PublicationStatus.SENT),
        ("3040", monday + timedelta(days=3), PublicationStatus.SENT),
        ("3041", monday + timedelta(days=3), PublicationStatus.FAILED),  # nobody saw it
        ("3042", monday + timedelta(days=7), PublicationStatus.SENT),  # the week after
    ):
        pub_id = repo.create_publication(
            _publication(number, PublicationKind.NEW_BILL, now, status=PublicationStatus.PENDING)
        )
        repo.mark_publication(pub_id, status, message_id=1, sent_at=when)

    found = repo.list_publications_between(CHANNEL, since=monday, until=monday + timedelta(days=7))

    assert [p.number for p in found] == ["3039", "3040"]


def test_a_digest_row_is_one_per_week_and_channel_and_is_about_no_bill(
    request: pytest.FixtureRequest, now: datetime
) -> None:
    repo = SqliteBillRepository(":memory:")
    request.addfinalizer(repo.close)
    repo.migrate()
    row = _publication(
        DIGEST_NUMBER,
        PublicationKind.DIGEST,
        now,
        ref="2026-W37",
        status=PublicationStatus.PENDING,
    )

    first = repo.create_publication(row)
    again = repo.create_publication(row)
    other_week = repo.create_publication(row.model_copy(update={"ref": "2026-W38"}))

    assert first == again  # the same week upserts its own row
    assert other_week != first
    stored = repo.get_publication(
        10, DIGEST_NUMBER, PublicationKind.DIGEST, CHANNEL, ref="2026-W37"
    )
    assert stored is not None and stored.id == first
    assert _tracked(repo, now) == []  # the sentinel joins no bill, so no tracker ever sees it
