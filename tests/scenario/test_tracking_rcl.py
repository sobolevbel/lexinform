"""Following a government project on RCL: stages, consultation, new text, the way to the Sejm."""

import datetime as dt
from dataclasses import replace

import pytest

from lexinform.adapters.telegram_format import MessageFormatter
from lexinform.consultation_batches import CONSULTATION_DELIVERY_PREFIX
from lexinform.errors import RclCatalogRejectedError
from lexinform.models import (
    SILENCED_BY_OPERATOR,
    ApplicantType,
    BillStatus,
    BillSubmission,
    ChangeReview,
    OutcomeStatus,
    PublicationKind,
    PublicationStatus,
    RclProject,
    RclStage,
    RunMode,
)
from lexinform.services.pipeline import RunOptions
from tests.document_review_cases import finding, review
from tests.fakes import FakeTextExtractor, make_analysis
from tests.harness import (
    CONSULTATION_FOLDERS,
    ELI,
    RCL,
    RCL_ID,
    START,
    TERM,
    World,
    act,
    detail,
    print_url,
    rcl_document,
    rcl_folder,
    rcl_project,
    rcl_stage,
    submission,
    submission_url,
    summary,
)

RM_DATE = dt.date(2026, 9, 8)
"""The day the project was handed to the Sejm on the fake RCL page."""

UZGODNIENIA_ONLY = (
    rcl_stage(2, "Uzgodnienia", "active"),
    rcl_stage(3, "Konsultacje publiczne", "not_started", modified=None),
    rcl_stage(14, "Skierowanie projektu ustawy do Sejmu", "not_started", modified=None),
)


def _followed_project(w: World, project: RclProject | None = None) -> RclProject:
    """A project discovered and published on the first run; the clock moved on by a day."""
    project = w.add_rcl_project(project)
    w.run()
    w.clock.advance(days=1)
    return project


def _moved(project: RclProject, *stages: object, **fields: object) -> RclProject:
    return project.model_copy(update={"stages": tuple(stages), **fields})


REWRITTEN = b"%PDF-rewritten"
OTHER_ACT = "Art. 1. Cudzoziemiec składa wniosek o zezwolenie wyłącznie elektronicznie. " * 50


def _rewritten(w: World, files: dict[str, bytes], url: str) -> None:
    """The file at `url` carries another act than the one analysed, not the same act again."""
    assert isinstance(w.extractor, FakeTextExtractor), "World builds a FakeTextExtractor"
    w.extractor.by_content[REWRITTEN] = OTHER_ACT
    files[url] = REWRITTEN


def test_reached_stage_is_posted_once() -> None:
    w = World()
    project = _followed_project(w)
    w.rcl.put(
        _moved(
            project,
            *project.stages[:3],
            rcl_stage(4, "Opiniowanie", "reached", modified=dt.date(2026, 9, 8)),
            rcl_stage(9, "Stały Komitet Rady Ministrów", "active", modified=dt.date(2026, 9, 8)),
            *project.stages[5:],
            modified=dt.date(2026, 9, 8),
        )
    )

    report = w.run()
    w.clock.advance(days=1)
    again = w.run()

    assert (report.tracked, report.updates, again.updates) == (1, 1, 0)
    bill, change, reply_to = w.publisher.updates[0]
    assert (bill.number, reply_to) == (RCL, w.card_id(RCL))
    assert [st.stage_name for st in change.new_stages] == ["9. Stały Komitet Rady Ministrów"]
    text = MessageFormatter("ru").status_update(bill, change).text
    # The header names the stage in the reader's language; the bullet keeps the original.
    assert "<b>Постоянный комитет Совета министров — UC164</b>" in text
    assert "• <i>9. Stały Komitet Rady Ministrów</i>" in text
    assert "Что дальше:</b> комитеты Совета министров и Komisja Prawnicza" in text


def test_unchanged_project_is_not_read_again_and_posts_nothing() -> None:
    w = World()
    _followed_project(w)
    reads = w.rcl.calls.count("get_project:12414100")

    report = w.run(full_track=True)

    assert (report.tracked, report.updates) == (1, 0)
    assert w.rcl.calls.count("get_project:12414100") == reads + 1
    assert not any(c.startswith("get_stage") for c in w.rcl.calls[-3:])  # catalogs unchanged


def test_consultation_opening_later_is_announced_with_the_deadline() -> None:
    w = World()
    early = rcl_project(consultation=None, stages=UZGODNIENIA_ONLY, modified=dt.date(2026, 9, 2))
    _followed_project(w, early)
    w.add_rcl_project(
        _moved(
            early,
            rcl_stage(2, "Uzgodnienia"),
            rcl_stage(3, "Konsultacje publiczne", "active", *CONSULTATION_FOLDERS),
            early.stages[2],
            modified=dt.date(2026, 9, 8),
        )
    )

    report = w.run()

    assert report.updates == 1
    bill, change, _ = w.publisher.updates[0]
    assert bill.consultation is not None and bill.consultation.end == dt.date(2026, 9, 8)
    text = MessageFormatter("ru").status_update(bill, change, today=dt.date(2026, 9, 8)).text
    assert "• <i>3. Konsultacje publiczne</i>" in text
    assert "направить замечания на dep.prawny@mswia.gov.pl до 8 сент 2026" in text
    assert change.consultation_opened and "#консультации" in text


def test_a_consultation_that_opens_without_a_new_stage_is_still_named() -> None:
    """The letter can appear under a stage the timeline already shows as reached, and then the
    post has no new stage to be named after: it went out headed «Обновление», over the one
    moment in the life of a government project that a reader can act on."""
    w = World()
    reached = rcl_stage(3, "Konsultacje publiczne", "reached")
    early = rcl_project(consultation=None, stages=(rcl_stage(2, "Uzgodnienia"), reached))
    _followed_project(w, early)
    w.add_rcl_project(
        _moved(
            early,
            early.stages[0],
            rcl_stage(
                3,
                "Konsultacje publiczne",
                "reached",
                *CONSULTATION_FOLDERS,
                modified=dt.date(2026, 9, 8),
            ),
            modified=dt.date(2026, 9, 8),
        )
    )

    report = w.run()

    assert report.updates == 1
    bill, change, _ = w.publisher.updates[0]
    assert change.new_stages == [] and change.consultation_opened
    text = MessageFormatter("ru").status_update(bill, change, today=dt.date(2026, 9, 8)).text
    assert "🗣 <b>Открылись публичные консультации — UC164</b>" in text
    assert "направить замечания на dep.prawny@mswia.gov.pl до 8 сент 2026" in text


def test_a_catalog_nobody_opened_is_read_on_the_next_refresh() -> None:
    """A stage the timeline filled in is not a stage that was read, and its own date never moves
    to say so. A project taken by its text keeps every catalog but one closed, and `refresh` used
    to take the stored copy for a reading of it — so the consultation letter of such a row stayed
    invisible for its whole life, and so does that of every row stored before `catalog_read`."""
    w = World()
    project = _followed_project(w)
    stored = w.bill(RCL).rcl
    assert stored is not None, "a followed project row keeps its project"
    as_with_text_left_it = tuple(
        st.model_copy(update={"folders": (), "catalog_read": False}) if st.is_consultation else st
        for st in stored.stages
    )
    w.repo.save_rcl(
        TERM,
        RCL,
        stored.model_copy(update={"stages": as_with_text_left_it, "consultation": None}),
    )
    w.rcl.put(project.model_copy(update={"modified": dt.date(2026, 9, 8)}))

    w.run()

    repaired = w.bill(RCL).rcl
    assert repaired is not None and repaired.consultation is not None, (
        "the watcher reads a catalog that was never read and finds the letter"
    )
    assert repaired.consultation.email == "dep.prawny@mswia.gov.pl"


def test_a_window_that_has_already_shut_is_not_announced_as_opening() -> None:
    """Reading the letter late is not an event: a project taken by its text arrives with no
    window at all, and the run that finally reads one must not invite the reader to a door that
    closed weeks ago. The data is still repaired, quietly — the card is written from it."""
    w = World()
    reached = rcl_stage(3, "Konsultacje publiczne", "reached")
    early = rcl_project(consultation=None, stages=(rcl_stage(2, "Uzgodnienia"), reached))
    _followed_project(w, early)
    w.clock.advance(days=30)  # the letter gave seven days from 01.09
    w.add_rcl_project(
        _moved(
            early,
            early.stages[0],
            rcl_stage(
                3,
                "Konsultacje publiczne",
                "reached",
                *CONSULTATION_FOLDERS,
                modified=dt.date(2026, 10, 8),
            ),
            modified=dt.date(2026, 10, 8),
        )
    )

    w.run()

    stored = w.bill(RCL)
    assert stored.rcl is not None and stored.rcl.consultation is not None, "the letter was read"
    assert stored.rcl.consultation.deadline == dt.date(2026, 9, 8)
    assert not any(change.consultation_opened for _, change, _ in w.publisher.updates)


def test_deadline_reminder_uses_the_letter_and_is_sent_once() -> None:
    w = World()  # clock: 2026-09-07; the letter gives 7 days from 2026-09-01
    _followed_project(
        w
    )  # first run posts the card; the reminder is due (3 days ahead) on this run too

    reminders = list(w.publisher.consultations)
    w.clock.advance(days=1)
    w.run()

    assert [b.number for b, _, _ in reminders] == [RCL]
    assert len(w.publisher.consultations) == 1
    pub = w.publication(RCL, PublicationKind.CONSULTATION_DEADLINE)
    assert pub is not None and pub.message_id is not None


def test_failed_opinions_notice_is_retried_on_the_next_run() -> None:
    w = World()
    project = _followed_project(w)
    with_positions = tuple(
        rcl_folder(f.id, f.name, rcl_document(900, "uwagi.pdf", created=dt.date(2026, 9, 8)))
        if f.kind == "positions"
        else f
        for f in CONSULTATION_FOLDERS
    )
    w.add_rcl_project(
        _moved(
            project,
            *project.stages[:2],
            rcl_stage(
                3, "Konsultacje publiczne", "reached", *with_positions, modified=dt.date(2026, 9, 8)
            ),
            *project.stages[3:],
            modified=dt.date(2026, 9, 8),
        )
    )
    w.publisher.fail_on = {RCL}
    failed = w.run()
    w.publisher.fail_on = set()
    w.clock.advance(days=1)

    retried = w.run()

    assert (failed.consultation_results_posted, retried.consultation_results_posted) == (0, 1)
    assert len(w.publisher.consultation_results) == 1
    stored = w.bill(RCL).rcl
    assert stored is not None and stored.consultation is not None, "the letter was read"
    assert stored.consultation.positions == 1


def test_published_opinions_are_announced_once() -> None:
    w = World(consultation_reviews_enabled=False, batch_kinds=frozenset({"consultation_review"}))
    project = _followed_project(w)
    with_positions = tuple(
        rcl_folder(
            f.id, f.name, rcl_document(900, "uwagi_fundacji.pdf", created=dt.date(2026, 9, 8))
        )
        if f.kind == "positions"
        else f
        for f in CONSULTATION_FOLDERS
    )
    w.add_rcl_project(
        _moved(
            project,
            *project.stages[:2],
            rcl_stage(
                3, "Konsultacje publiczne", "reached", *with_positions, modified=dt.date(2026, 9, 8)
            ),
            *project.stages[3:],
            modified=dt.date(2026, 9, 8),
        )
    )

    report = w.run()
    w.clock.advance(days=1)
    again = w.run()

    assert (report.consultation_results_posted, again.consultation_results_posted) == (1, 0)
    assert report.updates == 0  # uploads into a folder are not a stage change
    bill, _ = w.publisher.consultation_results[0]
    assert bill.rcl is not None and bill.rcl.consultation is not None, "the letter was read"
    assert bill.rcl.consultation.positions == 1


def test_new_text_version_is_re_analysed_and_the_update_lists_the_changes() -> None:
    w = World()
    project = _followed_project(w)
    new_text = rcl_folder(
        777, "Projekt", rcl_document(801, "projekt_po_KP.pdf", created=dt.date(2026, 9, 8))
    )
    w.add_rcl_project(
        _moved(
            project,
            *project.stages[:4],
            rcl_stage(9, "Stały Komitet Rady Ministrów", "reached", modified=dt.date(2026, 9, 8)),
            rcl_stage(10, "Komisja Prawnicza", "active", new_text, modified=dt.date(2026, 9, 8)),
            *project.stages[5:],
            modified=dt.date(2026, 9, 8),
        )
    )
    _rewritten(w, w.rcl.files, new_text.documents[0].url)

    report = w.run()

    assert (report.updates, report.reanalyzed) == (1, 1)
    bill, change, _ = w.publisher.updates[0]
    assert change.content_changed
    assert bill.analysis is not None and bill.analysis.revision == 2
    assert bill.analysis.source_url == new_text.documents[0].url
    assert w.llm.contexts[-1].previous_summary is not None


# 426,000 characters, far over any per-bill limit, and dense with hits from end to end: what
# the cut keeps then really does fill the budget it was cut to, which is where the count of the
# excerpt can come back over the limit the whole text was scaled to fit.
_TOO_BIG = "Art. 500. Przepis dotyczy cudzoziemców przebywających na terytorium RP. " * 6_000


def _new_text_stage(w: World, project: RclProject, *, act_changed: bool = False) -> RclProject:
    """The project with a fresh redaction of its text under Komisja Prawnicza."""
    moved = w.add_rcl_project(
        _moved(
            project,
            *project.stages[:4],
            rcl_stage(9, "Stały Komitet Rady Ministrów", "reached", modified=dt.date(2026, 9, 8)),
            rcl_stage(
                10,
                "Komisja Prawnicza",
                "active",
                rcl_folder(
                    777,
                    "Projekt",
                    rcl_document(801, "projekt_po_KP.pdf", created=dt.date(2026, 9, 8)),
                ),
                modified=dt.date(2026, 9, 8),
            ),
            *project.stages[5:],
            modified=dt.date(2026, 9, 8),
        )
    )
    if act_changed:
        _rewritten(w, w.rcl.files, rcl_document(801, "projekt_po_KP.pdf").url)
    return moved


SMALL_CHANGE = b"%PDF-small"


def _small_change(w: World) -> None:
    """The redaction differs from the analysed act in one year: 2034 against the default text."""
    assert isinstance(w.extractor, FakeTextExtractor), "World builds a FakeTextExtractor"
    act = w.extractor.text + "Art. 9. Przepisy stosuje się do dnia 31 grudnia 2034 r. "
    changed = act.replace("2034", "2033")
    w.extractor.text = act
    w.extractor.by_content[SMALL_CHANGE] = changed
    w.rcl.files[rcl_document(801, "projekt_po_KP.pdf").url] = SMALL_CHANGE


def test_a_small_change_the_review_calls_immaterial_is_not_read() -> None:
    w = World()
    project = w.add_rcl_project()
    _small_change(w)
    w.run()
    w.clock.advance(days=1)
    _new_text_stage(w, project)
    w.rcl.files[rcl_document(801, "projekt_po_KP.pdf").url] = SMALL_CHANGE
    w.llm.change_script[RCL] = ChangeReview(material=False, confidence=0.95, rationale="год")

    report = w.run()

    assert report.reanalyzed == 0
    (ctx,) = w.llm.change_contexts
    assert [(p.old, p.new) for p in ctx.passages] == [("2034", "2033")]
    assert "Art. 9." in ctx.old_law and "2034" in ctx.old_law
    assert "Art. 9." in ctx.new_law and "2033" in ctx.new_law
    assert [c.kind for c in report.llm_calls] == ["change_review"]
    analysis = w.bill(RCL).analysis
    assert analysis is not None and analysis.revision == 1
    assert analysis.source_url == rcl_document(801, "projekt_po_KP.pdf").url


def test_a_small_change_the_review_calls_material_is_read() -> None:
    w = World()
    project = w.add_rcl_project()
    _small_change(w)
    w.run()
    w.clock.advance(days=1)
    _new_text_stage(w, project)
    w.rcl.files[rcl_document(801, "projekt_po_KP.pdf").url] = SMALL_CHANGE

    report = w.run()

    assert report.reanalyzed == 1
    assert [c.kind for c in report.llm_calls] == ["change_review", "reanalysis"]


def test_a_replaced_old_file_cannot_prove_the_new_text_unchanged() -> None:
    w = World()
    project = w.add_rcl_project()
    _small_change(w)
    w.run()
    previous = w.bill(RCL).analysis
    assert previous is not None and previous.source_url is not None
    w.clock.advance(days=1)
    _new_text_stage(w, project)
    w.rcl.files[rcl_document(801, "projekt_po_KP.pdf").url] = SMALL_CHANGE
    w.rcl.files[previous.source_url] = SMALL_CHANGE
    w.pipeline = replace(w.container).pipeline(dry_run=False)

    report = w.run()

    assert report.reanalyzed == 1
    assert w.llm.change_contexts == []
    assert w.bill(RCL).analysis is not None and w.bill(RCL).analysis != previous


def test_a_redaction_that_leaves_the_act_alone_is_not_read_or_reviewed() -> None:
    w = World()
    project = _followed_project(w)
    _new_text_stage(w, project)

    report = w.run()

    assert report.reanalyzed == 0 and w.llm.change_contexts == []
    analysis = w.bill(RCL).analysis
    assert analysis is not None and analysis.revision == 1


def test_a_re_analysis_too_big_to_cut_down_is_read_anyway_rather_than_failing() -> None:
    """The per-bill guard refuses a first analysis and never a re-analysis.

    A refusal here has nowhere to go: `reanalyze_bill` is called from the tracking loop, whose
    per-bill `except` would count a failure and move on, so the same text would be offered and
    refused every run, with no `skipped_cost` row to `reset` and no `/unskip` to undo — and the
    card would go on describing the text before this one.
    """
    extractor = FakeTextExtractor()
    w = World(extractor=extractor, max_bill_cost_usd=0.01, text_budget_chars=1_000_000)
    project = _followed_project(w)
    extractor.text = _TOO_BIG  # over the limit by ~100x: nothing left to cut down to

    _new_text_stage(w, project)

    report = w.run()

    assert (report.reanalyzed, report.errors) == (1, [])
    analysis = w.bill(RCL).analysis
    assert analysis is not None and analysis.revision == 2


def test_a_re_analysis_that_counts_over_the_limit_after_the_cut_is_still_read() -> None:
    """The second refusal, and the live one: what `excerpts` keeps tokenizes worse than the ratio
    the whole document measured, so the cut text can still count over the limit."""
    extractor = FakeTextExtractor()
    w = World(extractor=extractor, max_bill_cost_usd=0.30, text_budget_chars=1_000_000)
    project = _followed_project(w)
    extractor.text = _TOO_BIG
    w.llm.count_overshoot = 1.5

    _new_text_stage(w, project)

    report = w.run()

    assert (report.reanalyzed, report.errors) == (1, [])
    assert w.llm.contexts[-1].truncated  # cut to fit, then sent even though it did not


def test_the_runs_cost_limit_holds_a_re_analysis_back_until_the_next_run() -> None:
    # The per-bill guard does not apply to a re-analysis on purpose, and until the limit covered
    # the tracking phase too, a new text was read whatever the run had already spent.
    other_act = "Art. 1. Cudzoziemiec składa wniosek elektronicznie. " * 50
    w = World(
        extractor=FakeTextExtractor(by_content={b"%PDF-new": other_act}), max_run_cost_usd=0.001
    )
    w.llm.MODEL = "claude-opus-5"  # priced: 100 in + 50 out per call ≈ $0.002
    project = _followed_project(w)
    w.add_bill("3039", "Projekt ustawy o cudzoziemcach")  # spends the budget before tracking
    new_text = rcl_folder(
        777, "Projekt", rcl_document(801, "projekt_po_KP.pdf", created=dt.date(2026, 9, 8))
    )
    moved = _moved(
        project,
        *project.stages[:4],
        rcl_stage(9, "Stały Komitet Rady Ministrów", "reached", modified=dt.date(2026, 9, 8)),
        rcl_stage(10, "Komisja Prawnicza", "active", new_text, modified=dt.date(2026, 9, 8)),
        *project.stages[5:],
        modified=dt.date(2026, 9, 8),
    )
    w.add_rcl_project(moved)
    w.rcl.files[new_text.documents[0].url] = b"%PDF-new"

    held = w.run()

    assert held.reanalyzed == 0 and not held.errors
    assert "tracking: run cost limit reached" in " ".join(held.notes)
    held_analysis = w.bill(RCL).analysis
    assert held_analysis is not None and held_analysis.revision == 1

    w.clock.advance(days=1)
    again = w.run()

    assert again.reanalyzed == 1  # nothing was written down, so the next run reads the same text
    analysis = w.bill(RCL).analysis
    assert analysis is not None and analysis.source_url == new_text.documents[0].url


def test_republished_identical_text_is_not_analysed_again() -> None:
    w = World()
    project = _followed_project(w)
    analysed = w.bill(RCL).analysis
    assert analysed is not None, "a followed project was analysed before its card"
    consulted = next(f for st in project.stages for f in st.folders if f.kind == "project")
    # Komisja Prawnicza republishes the same three files (projekt, uzasadnienie, OSR) in its
    # own folder: new URLs, same text.
    same_files = rcl_folder(
        777,
        "Projekt",
        *(
            rcl_document(900 + i, doc.name, created=dt.date(2026, 9, 8))
            for i, doc in enumerate(consulted.documents)
        ),
    )
    w.add_rcl_project(
        _moved(
            project,
            *project.stages[:4],
            rcl_stage(9, "Stały Komitet Rady Ministrów", "reached", modified=dt.date(2026, 9, 8)),
            rcl_stage(10, "Komisja Prawnicza", "active", same_files, modified=dt.date(2026, 9, 8)),
            *project.stages[5:],
            modified=dt.date(2026, 9, 8),
        )
    )

    report = w.run()

    assert (report.updates, report.reanalyzed) == (1, 0)  # the stage is news, the text is not
    bill, change, _ = w.publisher.updates[0]
    assert not change.content_changed
    assert bill.analysis is not None and bill.analysis.revision == analysed.revision
    assert bill.analysis.source_url == same_files.documents[0].url  # repointed, not re-read
    assert len(w.llm.contexts) == 1


def test_hand_over_to_the_sejm_then_the_druk_continues_the_thread() -> None:
    w = World()
    project = _followed_project(w)
    w.rcl.put(
        _moved(
            project,
            *project.stages[:6],
            rcl_stage(
                14, "Skierowanie projektu ustawy do Sejmu", "active", modified=dt.date(2026, 9, 8)
            ),
            modified=dt.date(2026, 9, 8),
            rm_number="RM-0610-139-26",
            sejm_url="http://www.sejm.gov.pl/Sejm7.nsf/agent.xsp?symbol=RPL&Id=RM-0610-139-26",
        )
    )
    sent = w.run()
    card_id = w.card_id(RCL)
    w.clock.advance(days=1)
    druk = summary("3100", project.title, change="2026-09-09T09:00:00").model_copy(
        update={"rcl_num": "RM-0610-139-26"}
    )
    w.gateway.processes.append(druk)
    w.gateway.details["3100"] = detail(druk, START)

    linked = w.run()

    assert sent.updates == 1
    sent_text = MessageFormatter("ru").status_update(*w.publisher.updates[0][:2]).text
    assert "<b>Проект направлен в Сейм — UC164</b>" in sent_text
    assert (linked.published, linked.linked, linked.updates) == (0, 1, 1)
    assert len(w.publisher.new_bills) == 1  # no second card for the druk
    bill, change, reply_to = w.publisher.updates[1]
    assert (bill.number, bill.linked_number, reply_to) == ("3100", RCL, card_id)
    update_text = MessageFormatter("ru").status_update(bill, change).text
    assert "Проекту присвоен номер druku: <b>3100</b>" in update_text
    assert "#kadencja10druk3100 #UC164" in update_text  # both tags find the thread
    assert w.bill(RCL).status is BillStatus.LINKED
    stored = w.bill("3100")
    assert stored.analysis is not None and stored.rcl is None
    assert stored.linked_wykaz_number == "UC164"
    # Every edit lands on the card: first the hand-over to the Sejm, then the druk's own card
    # in the same message, carrying both tags.
    assert {message for _, message in w.publisher.edits} == {card_id}
    edited, _ = w.publisher.edits[-1]
    assert edited.number == "3100"
    assert "#kadencja10druk3100 #UC164" in w.publisher.edited[-1][0].text


GOVERNMENT_RPW = "RPW/35455/2026"


def _government_entry(w: World, title: str, **overrides: object) -> BillSubmission:
    """The Sejm logged the project under an RPW number; RCL resolves the RM number it carries."""
    w.rcl.rm_numbers["RM-0610-139-26"] = RCL_ID
    entry = submission(
        number=GOVERNMENT_RPW,
        title=f"Rządowy {title[0].lower()}{title[1:]}",
        applicant=ApplicantType.GOVERNMENT,
        date_of_receipt=RM_DATE,
        public_consultation=False,
        consultation_start=None,
        consultation_end=None,
        senders_number="RM-0610-139-26",
        **overrides,
    )
    w.gateway.submissions.append(entry)
    w.gateway.files[submission_url(GOVERNMENT_RPW)] = b"%PDF"
    return entry


def _handed_over(project: RclProject, *, rm_number: str | None = "RM-0610-139-26") -> RclProject:
    return _moved(
        project,
        *project.stages[:6],
        rcl_stage(14, "Skierowanie projektu ustawy do Sejmu", "active", modified=RM_DATE),
        modified=RM_DATE,
        rm_number=rm_number,
    )


@pytest.mark.parametrize("already_analysed", [False, True])
def test_redated_rcl_project_whose_old_act_is_in_force_is_silent(already_analysed: bool) -> None:
    w = World()
    old = dt.date(2025, 9, 9)
    project = rcl_project(created=old, rm_number="RM-0610-168-25", status="otwarty")
    w.add_rcl_project(
        _moved(
            project,
            *project.stages[:6],
            rcl_stage(14, "Skierowanie projektu ustawy do Sejmu", "reached", modified=old),
        )
    )
    if already_analysed:
        w.run(max_publish=0)
        assert w.bill(RCL).analysis is not None
    druk = summary("1685", project.title, change="2025-09-30").model_copy(
        update={
            "document_date": old,
            "rcl_num": project.rm_number,
            "eli": ELI,
            "closure_date": dt.date(2025, 9, 12),
            "passed": True,
        }
    )
    w.gateway.processes.append(druk)
    w.gateway.details[druk.number] = detail(druk, START)
    w.gateway.acts[ELI] = act(entry_into_force=dt.date(2025, 9, 30))

    report = w.run()
    again = w.run()

    assert (report.linked, again.linked) == (1, 0)
    assert w.bill(RCL).linked_number == druk.number
    stored = w.bill(druk.number)
    assert stored.status is BillStatus.SKIPPED_CLOSED
    assert stored.act == w.gateway.acts[ELI]
    assert stored.analysis is None
    assert [context.number for context in w.llm.contexts] == ([RCL] if already_analysed else [])
    assert w.publisher.new_bills == [] and w.publisher.updates == []
    assert w.publication(druk.number, PublicationKind.ACT_PUBLISHED) is None


def test_the_sejms_entry_of_a_followed_project_is_told_in_its_thread_and_gets_no_card() -> None:
    """UDER106 (21 Oct 2026): its RPW entry was read again and carded beside the project's card."""
    w = World()
    project = _followed_project(
        w, rcl_project(title="Projekt ustawy o zmianie ustawy o cudzoziemcach")
    )
    w.rcl.put(_handed_over(project))
    _government_entry(w, project.title)

    report = w.run()

    assert w.repo.get(TERM, GOVERNMENT_RPW) is None
    assert [bill.number for bill, _ in w.publisher.new_bills] == [RCL]
    assert [ctx.number for ctx in w.llm.contexts] == [RCL]  # the entry's text is not read again
    assert report.updates == 1
    stored = w.bill(RCL)
    assert stored.submission is not None and stored.submission.number == GOVERNMENT_RPW
    bill, change, reply_to = w.publisher.updates[0]
    assert reply_to == w.card_id(RCL)
    text = MessageFormatter("ru").status_update(bill, change).text
    assert f"Сейм получил проект 8 сент 2026: <b>{GOVERNMENT_RPW}</b>" in text


def test_an_entry_the_sejm_lists_days_after_its_receipt_still_joins_the_project() -> None:
    w = World()
    project = _followed_project(
        w, rcl_project(title="Projekt ustawy o zmianie ustawy o cudzoziemcach")
    )
    w.rcl.put(_handed_over(project))
    _government_entry(w, project.title)
    listed_late = dt.datetime.combine(RM_DATE + dt.timedelta(days=3), dt.time(), tzinfo=dt.UTC)

    w.run(since=listed_late)

    stored = w.bill(RCL).submission
    assert w.repo.get(TERM, GOVERNMENT_RPW) is None
    assert stored is not None and stored.number == GOVERNMENT_RPW


def test_the_projects_entry_naming_its_carded_druk_later_links_the_two() -> None:
    w = World()
    project = _followed_project(
        w, rcl_project(title="Projekt ustawy o zmianie ustawy o cudzoziemcach")
    )
    w.rcl.put(_handed_over(project))
    entry = _government_entry(w, project.title)
    w.run()
    w.clock.advance(days=1)
    druk = summary("3100", f"Rządowy {project.title[0].lower()}{project.title[1:]}")
    w.repo.upsert_summary(druk, now=w.clock.now())
    analysis = w.bill(RCL).analysis
    assert analysis is not None, "the project was analysed on the first run"
    w.repo.save_analysis(TERM, "3100", analysis)
    w.gateway.processes.append(druk)
    w.gateway.details["3100"] = detail(druk, START)
    carded = w.container.publishing_service(dry_run=False).publish_new(min_score=3, limit=10)
    w.gateway.submissions[-1] = entry.model_copy(update={"print_number": "3100"})

    report = w.run()

    assert carded.published == 1
    assert report.linked == 1
    assert w.bill(RCL).status is BillStatus.LINKED
    assert w.bill(RCL).linked_number == "3100"


def test_a_druk_the_entry_names_after_discovery_gets_no_card_of_its_own() -> None:
    w = World()
    project = _followed_project(
        w, rcl_project(title="Projekt ustawy o zmianie ustawy o cudzoziemcach")
    )
    w.rcl.put(_handed_over(project))
    entry = _government_entry(w, project.title)
    w.run()
    w.clock.advance(days=1)
    druk = summary("3100", f"Rządowy {project.title[0].lower()}{project.title[1:]}")
    w.repo.upsert_summary(druk, now=w.clock.now())
    analysis = w.bill(RCL).analysis
    assert analysis is not None, "the project was analysed on the first run"
    w.repo.save_analysis(TERM, "3100", analysis)
    w.gateway.submissions[-1] = entry.model_copy(update={"print_number": "3100"})

    published = w.container.publishing_service(dry_run=False).publish_new(min_score=3, limit=10)

    stamped = w.bill(RCL).rcl
    assert published.published == 0
    assert stamped is not None and stamped.print_number == "3100"


def test_the_sejms_entry_names_the_project_before_rcl_shows_its_rm_number() -> None:
    w = World()
    project = _followed_project(
        w, rcl_project(title="Projekt ustawy o zmianie ustawy o cudzoziemcach")
    )
    w.rcl.put(_handed_over(project, rm_number=None))
    _government_entry(w, project.title)

    w.run()
    w.clock.advance(days=1)
    w.run(full_track=True)

    assert w.repo.get(TERM, GOVERNMENT_RPW) is None
    stored = w.bill(RCL).rcl
    assert stored is not None and stored.rm_number == "RM-0610-139-26"  # kept over the refresh
    assert w.rcl.calls.count("resolve_project_id:RM-0610-139-26") == 1


def test_the_druk_of_a_project_the_sejm_logged_keeps_the_sejms_entry() -> None:
    w = World()
    project = _followed_project(
        w, rcl_project(title="Projekt ustawy o zmianie ustawy o cudzoziemcach")
    )
    w.rcl.put(_handed_over(project))
    entry = _government_entry(w, project.title)
    w.run()
    w.clock.advance(days=1)
    w.gateway.submissions[-1] = entry.model_copy(update={"print_number": "3100"})
    druk = summary("3100", project.title, change="2026-09-09T09:00:00").model_copy(
        update={"rcl_num": "RM-0610-139-26"}
    )
    w.gateway.processes.append(druk)
    w.gateway.details["3100"] = detail(druk, START)

    report = w.run()

    assert report.linked == 1 and report.published == 0
    printed = w.bill("3100")
    assert printed.submission is not None and printed.submission.number == GOVERNMENT_RPW
    assert w.card_id("3100") == w.card_id(RCL)
    assert w.repo.get(TERM, GOVERNMENT_RPW) is None


def test_an_entry_read_while_rcl_could_not_name_its_project_still_gets_no_card() -> None:
    w = World(batch_only=True)
    project = w.add_rcl_project(
        rcl_project(title="Projekt ustawy o zmianie ustawy o cudzoziemcach")
    )
    w.run()
    w.batch.resolve()
    w.run()
    w.clock.advance(days=1)
    w.rcl.put(_handed_over(project))
    _government_entry(w, project.title)
    w.rcl.outages.add("resolve_project_id")
    w.run()
    w.rcl.outages.clear()
    w.batch.resolve()
    w.clock.advance(days=1)

    w.run()

    assert w.bill(GOVERNMENT_RPW).analysis is not None  # read while nothing could tell
    assert [bill.number for bill, _ in w.publisher.new_bills] == [RCL]


def _entry_row_beside_the_project(w: World) -> RclProject:
    """A followed project whose Sejm entry got a row of its own, silenced by the operator."""
    project = w.add_rcl_project(
        rcl_project(title="Projekt ustawy o zmianie ustawy o cudzoziemcach")
    )
    w.run()
    w.batch.resolve()
    w.run()
    w.clock.advance(days=1)
    w.rcl.put(_handed_over(project))
    _government_entry(w, project.title)
    w.rcl.outages.add("resolve_project_id")
    w.run()
    w.rcl.outages.clear()
    w.batch.resolve()
    w.clock.advance(days=1)
    w.run()
    w.repo.reset_bill(
        TERM, GOVERNMENT_RPW, BillStatus.SKIPPED_PREFILTER, reason=SILENCED_BY_OPERATOR
    )
    w.clock.advance(days=1)
    return project


def _druk_of_the_entry(w: World, project: RclProject, *, rcl_num: str | None) -> None:
    entry = next(sub for sub in w.gateway.submissions if sub.number == GOVERNMENT_RPW)
    w.gateway.submissions[w.gateway.submissions.index(entry)] = entry.model_copy(
        update={"print_number": "3100"}
    )
    druk = summary("3100", project.title, change="2026-09-12T09:00:00").model_copy(
        update={"rcl_num": rcl_num}
    )
    w.gateway.processes.append(druk)
    w.gateway.details["3100"] = detail(druk, START)


def test_the_druk_of_a_silenced_sejm_entry_continues_the_projects_thread() -> None:
    """UDER106 (23 Oct 2026): druk 3267 was carded beside the project's card."""
    w = World(batch_only=True)
    project = _entry_row_beside_the_project(w)
    _druk_of_the_entry(w, project, rcl_num="RM-0610-139-26")

    report = w.run(since=w.clock.now() - dt.timedelta(hours=12))  # the project is not in it
    w.batch.resolve()
    w.clock.advance(days=1)
    w.run(full_track=True)

    assert report.linked == 2
    assert [bill.number for bill, _ in w.publisher.new_bills] == [RCL]
    assert w.card_id("3100") == w.card_id(RCL)
    assert w.bill(RCL).status is BillStatus.LINKED
    assert w.bill("3100").status is not BillStatus.SKIPPED_PREFILTER


def test_a_druk_whose_project_holds_the_thread_gets_no_card_and_tracking_links_it() -> None:
    w = World()
    project = _followed_project(
        w, rcl_project(title="Projekt ustawy o zmianie ustawy o cudzoziemcach")
    )
    w.rcl.put(_handed_over(project))
    w.run()
    w.clock.advance(days=1)
    druk = summary("3100", project.title, change="2026-09-12T09:00:00").model_copy(
        update={"rcl_num": "RM-0610-139-26"}
    )
    w.repo.upsert_summary(druk, now=w.clock.now())
    analysis = w.bill(RCL).analysis
    assert analysis is not None, "the project was analysed on the first run"
    w.repo.save_analysis(TERM, "3100", analysis)
    w.gateway.processes.append(druk)
    w.gateway.details["3100"] = detail(druk, START)

    published = w.container.publishing_service(dry_run=False).publish_new(min_score=3, limit=10)
    stamped = w.bill(RCL).rcl
    report = w.run()

    assert published.published == 0
    assert stamped is not None and stamped.print_number == "3100"
    assert report.linked == 1
    assert [bill.number for bill, _ in w.publisher.new_bills] == [RCL]
    assert w.card_id("3100") == w.card_id(RCL)


LETTERED = b"%PDF-government-letter"


def _druk_without_rcl_num(w: World, title: str, letter: str) -> None:
    """The Sejm names no `rclNum` and no `/bills` entry; only the print's letter carries the RM."""
    assert isinstance(w.extractor, FakeTextExtractor), "World builds a FakeTextExtractor"
    druk = summary("3100", f"Rządowy {title[0].lower()}{title[1:]}", change="2026-09-12T09:00:00")
    w.repo.upsert_summary(druk, now=w.clock.now())
    analysis = w.bill(RCL).analysis
    assert analysis is not None, "the project was analysed on the first run"
    w.repo.save_analysis(TERM, "3100", analysis)
    w.gateway.processes.append(druk)
    w.gateway.details["3100"] = detail(druk, START)
    w.attach_pdf("3100", druk.title)
    w.gateway.files[print_url("3100")] = LETTERED
    w.extractor.by_content[LETTERED] = (
        f"Prezes Rady Ministrów\n{letter}\n\nPan\nMarszałek Sejmu\n" + w.extractor.text
    )


def test_a_druk_whose_process_names_no_rm_number_is_linked_by_its_cover_letter() -> None:
    w = World()
    project = _followed_project(
        w, rcl_project(title="Projekt ustawy o zmianie ustawy o cudzoziemcach")
    )
    w.rcl.put(_handed_over(project))
    w.run()
    w.clock.advance(days=1)
    _druk_without_rcl_num(w, project.title, "RM-0610-139-26")

    published = w.container.publishing_service(dry_run=False).publish_new(min_score=3, limit=10)
    report = w.run()

    assert published.published == 0
    assert w.bill("3100").summary.rcl_num == "RM-0610-139-26"
    assert report.linked == 1
    assert [bill.number for bill, _ in w.publisher.new_bills] == [RCL]
    assert w.card_id("3100") == w.card_id(RCL)


def test_a_cover_letter_naming_another_project_leaves_the_druk_its_own_card() -> None:
    w = World()
    project = _followed_project(
        w, rcl_project(title="Projekt ustawy o zmianie ustawy o cudzoziemcach")
    )
    w.rcl.put(_handed_over(project))
    w.run()
    w.clock.advance(days=1)
    _druk_without_rcl_num(w, project.title, "RM-0610-77-26")

    published = w.container.publishing_service(dry_run=False).publish_new(min_score=3, limit=10)

    project_row = w.bill(RCL).rcl
    assert published.published == 1
    assert project_row is not None and project_row.print_number is None


def test_asking_for_the_sejms_entry_of_a_followed_project_answers_with_the_project() -> None:
    w = World()
    project = _followed_project(
        w, rcl_project(title="Projekt ustawy o zmianie ustawy o cudzoziemcach")
    )
    w.rcl.put(_handed_over(project))
    _government_entry(w, project.title)

    found = w.container.bill_lookup().load(GOVERNMENT_RPW)

    assert found.number == RCL
    assert w.repo.get(TERM, GOVERNMENT_RPW) is None


def test_the_sejms_entry_of_a_skipped_project_is_judged_on_its_own() -> None:
    w = World()
    skipped = rcl_project(title="Projekt ustawy o zmianie niektórych ustaw", keywords=(), stages=())
    w.add_rcl_project(skipped.model_copy(update={"rm_number": "RM-0610-139-26"}))
    w.run()
    w.clock.advance(days=1)
    _government_entry(w, "Projekt ustawy o zmianie ustawy o cudzoziemcach")

    w.run()

    assert w.bill(GOVERNMENT_RPW).status is not BillStatus.LINKED
    assert GOVERNMENT_RPW in [bill.number for bill, _ in w.publisher.new_bills]


def test_druk_of_a_skipped_project_goes_the_normal_way() -> None:
    w = World()
    skipped = rcl_project(title="Projekt ustawy o zmianie niektórych ustaw", keywords=(), stages=())
    w.add_rcl_project(skipped)
    w.run()
    w.rcl.rm_numbers["RM-0610-1-26"] = skipped.id  # the RCL page does not show the RM number yet
    w.add_bill("3101", "Projekt ustawy o cudzoziemcach")
    druk = w.gateway.processes[-1].model_copy(
        update={
            "rcl_num": "RM-0610-1-26",
            "change_date": dt.datetime(2026, 9, 9, 9, 0, tzinfo=dt.UTC),
        }
    )
    w.gateway.processes[-1] = druk
    w.gateway.details["3101"] = detail(druk, START)
    w.clock.advance(days=1)

    report = w.run()

    assert (report.discovered, report.published, report.linked) == (1, 1, 0)
    assert w.rcl.calls.count("resolve_project_id:RM-0610-1-26") == 1


def test_project_closed_on_rcl_ends_the_thread_once() -> None:
    w = World()
    project = _followed_project(w)
    w.rcl.put(project.model_copy(update={"status": "zamknięty", "modified": dt.date(2026, 9, 8)}))

    report = w.run()
    w.clock.advance(days=1)
    again = w.run()

    assert (report.updates, again.updates) == (1, 0)
    _, change, _ = w.publisher.updates[0]
    assert change.closure_detected and not change.new_stages


def test_rcl_outage_during_tracking_is_reported_and_sejm_tracking_goes_on() -> None:
    w = World()
    _followed_project(w)
    w.add_bill("3039", "Projekt ustawy o cudzoziemcach")
    w.run()
    w.clock.advance(days=1)
    w.rcl.outages.add("get_project")

    report = w.run(full_track=True)

    assert report.tracked == 2  # the RCL project (failed) and the druk
    assert any("tracking: RCL: RCL unavailable" in e for e in report.errors)


@pytest.mark.parametrize("workers", [1, 4])
def test_one_rejected_catalog_does_not_stop_later_rcl_projects(
    workers: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = World(workers=workers)
    early = w.add_rcl_project()
    later = w.add_rcl_project(
        rcl_project(id=RCL_ID + 1, title="Projekt ustawy o cudzoziemcach", rm_number=None)
    )
    w.run()
    w.clock.advance(days=1)
    today = w.clock.now().date()
    stage = rcl_stage(22, "Rada Ministrów", "active", modified=today)
    w.rcl.put(_moved(early, *early.stages, stage, modified=today))
    w.rcl.put(later.model_copy(update={"status": "zamknięty", "modified": today}))
    get_stage = w.rcl.get_stage

    def reject_one(project_id: int, stage_id: int) -> RclStage:
        if project_id == early.id and stage_id == stage.id:
            raise RclCatalogRejectedError("catalog request rejected")
        return get_stage(project_id, stage_id)

    with monkeypatch.context() as patch:
        patch.setattr(w.rcl, "get_stage", reject_one)
        partial = w.run(discover=False, full_track=True)
    recovered = w.run(discover=False, full_track=True)

    assert partial.errors == ["tracking: RCL: RCL unavailable: catalog request rejected"]
    assert (partial.updates, recovered.updates) == (1, 1)
    assert [bill.number for bill, _, _ in w.publisher.updates] == [f"RCL/{later.id}", RCL]


def test_a_handed_over_project_asks_the_sejm_for_its_druk_every_run() -> None:
    """Sejm discovery stamps the print number only on the run that first sees the druk; without
    a second chance a project whose process carries no `rclNum` stays at "sent to the Sejm"."""
    w = World()
    project = _followed_project(w)
    w.rcl.put(
        _moved(
            project,
            *project.stages[:6],
            rcl_stage(
                14, "Skierowanie projektu ustawy do Sejmu", "active", modified=dt.date(2026, 9, 8)
            ),
            modified=dt.date(2026, 9, 8),
            rm_number="RM-0610-139-26",
        )
    )
    w.run()
    card_id = w.card_id(RCL)

    # The druk exists, and discovery does not run: only tracking can find it.
    w.clock.advance(days=1)
    druk = summary("3100", project.title, change="2026-09-09T09:00:00").model_copy(
        update={"rcl_num": "RM-0610-139-26"}
    )
    w.gateway.processes.append(druk)
    w.gateway.details["3100"] = detail(druk, START)

    linked = w.run(discover=False)

    assert linked.linked == 1
    assert w.bill(RCL).status is BillStatus.LINKED
    assert w.publication("3100", PublicationKind.NEW_BILL) is not None
    assert w.card_id("3100") == card_id


def test_the_druk_of_a_project_whose_act_is_out_brings_the_act_with_it() -> None:
    """RCL project 12405609 was picked up on 2026-09-13; its druk 2172 had been Dz.U. 2026
    poz. 203 since February and in force since March. Nothing fetched that act — the print is
    created during the tracking phase, after the list `_check_processes` and `CardRefresher`
    work from was taken, and it is past every window `list_tracked` follows a closed bill for —
    so the thread was told «дальше: публикация в Dziennik Ustaw · без движения уже 6 мес.» over
    a law that had been applying for half a year, and nothing would ever have corrected it.
    """
    w = World()
    project = _followed_project(w)
    w.rcl.put(
        _moved(
            project,
            *project.stages[:6],
            rcl_stage(14, "Skierowanie projektu ustawy do Sejmu", "active", modified=RM_DATE),
            modified=RM_DATE,
            rm_number="RM-0610-139-26",
        )
    )
    w.run()
    w.clock.advance(days=1)
    druk = summary("3100", project.title, change="2026-09-09T09:00:00").model_copy(
        update={
            "rcl_num": "RM-0610-139-26",
            "closure_date": dt.date(2026, 2, 3),
            "passed": True,
            "eli": ELI,
            "display_address": "Dz.U. 2026 poz. 1099",
        }
    )
    w.gateway.processes.append(druk)
    w.gateway.details["3100"] = detail(druk, START)
    w.gateway.acts[ELI] = act(entry_into_force=dt.date(2026, 3, 5), in_force="IN_FORCE")

    report = w.run()

    assert (report.linked, report.acts_published) == (1, 1)
    stored = w.bill("3100")
    assert stored.act is not None and stored.act.entry_into_force == dt.date(2026, 3, 5)
    edited, message_id = w.publisher.edits[-1]
    assert (edited.number, message_id) == ("3100", w.card_id(RCL))
    card = w.publisher.edited[-1][0].text
    assert "Dz.U. 2026 poz. 1099" in card
    assert "публикация в Dziennik Ustaw" not in card
    assert "без движения" not in card


RM = "RM-0610-139-26"


def _druk_the_listing_does_not_link(w: World, title: str) -> None:
    """Druk 3100 of the project: its detail names the RM number, its listing row does not."""
    w.add_bill("3100", title)
    w.gateway.details["3100"] = w.gateway.details["3100"].model_copy(update={"rcl_num": RM})


def _listing_names_the_project(w: World) -> None:
    w.gateway.processes = [
        p.model_copy(update={"rcl_num": RM}) if p.number == "3100" else p
        for p in w.gateway.processes
    ]
    w.gateway.details["3100"] = w.gateway.details["3100"].model_copy(update={"rcl_num": RM})


def test_a_project_whose_druk_already_has_a_card_gets_no_second_one() -> None:
    w = World(llm_script={RCL: make_analysis(score=2), "3100": make_analysis(score=3)})
    project = w.add_rcl_project(rcl_project(rm_number=RM))
    w.run()
    w.clock.advance(days=1)
    _druk_the_listing_does_not_link(w, project.title)
    carded = w.run()
    druk_card = w.card_id("3100")
    druk_analysis = w.bill("3100").analysis
    w.llm.script[RCL] = make_analysis(score=3)
    _new_text_stage(w, project)
    w.clock.advance(days=1)
    w.run()
    w.clock.advance(days=1)

    lifted = w.run()

    assert carded.linked == 1  # the druk's detail named the project: the database links them
    assert lifted.published == 0
    assert [bill.number for bill, _ in w.publisher.new_bills] == ["3100"]
    assert w.publication(RCL, PublicationKind.NEW_BILL) is None
    assert w.bill(RCL).status is BillStatus.LINKED
    assert w.card_id("3100") == druk_card
    assert w.bill("3100").analysis == druk_analysis
    assert w.publisher.updates == []


def test_a_project_found_after_its_druk_is_not_read_and_joins_the_druks_thread() -> None:
    w = World()
    w.add_bill("3100", "Projekt ustawy o cudzoziemcach")
    _listing_names_the_project(w)
    w.run()
    druk_card = w.card_id("3100")
    w.add_rcl_project(rcl_project(rm_number=RM))
    w.clock.advance(days=1)

    report = w.run()

    assert (report.rcl_discovered, report.published, report.linked) == (1, 0, 1)
    assert [ctx.number for ctx in w.llm.contexts] == ["3100"]
    assert w.bill(RCL).status is BillStatus.LINKED
    assert w.card_id("3100") == druk_card
    assert [bill.number for bill, _ in w.publisher.new_bills] == ["3100"]


def test_the_druk_of_a_carded_project_is_joined_before_it_is_read() -> None:
    w = World()
    project = w.add_rcl_project()
    w.run()
    card_id = w.card_id(RCL)
    w.rcl.rm_numbers[RM] = project.id  # the RCL page does not show the RM number yet
    w.clock.advance(days=1)
    _druk_the_listing_does_not_link(w, project.title)
    _rewritten(w, w.gateway.files, print_url("3100"))

    report = w.run()

    assert (report.discovered, report.published, report.linked) == (0, 0, 1)
    assert [bill.number for bill, _ in w.publisher.new_bills] == [RCL]
    read = [ctx for ctx in w.llm.contexts if ctx.number == "3100"]
    assert len(read) == 1 and read[0].previous_summary is not None  # the linker's re-analysis
    bill, _, reply_to = w.publisher.updates[-1]
    assert (bill.number, reply_to) == ("3100", card_id)


def test_a_druk_carded_beside_its_projects_card_keeps_its_own_thread() -> None:
    """The API named the project only after the druk had been read and carded."""
    w = World()
    project = w.add_rcl_project(rcl_project(rm_number=RM))
    w.run()
    w.clock.advance(days=1)
    w.add_bill("3100", project.title)
    w.run()
    druk_card = w.card_id("3100")
    _listing_names_the_project(w)
    w.clock.advance(days=1)

    linked = w.run()

    assert linked.linked == 1 and w.bill(RCL).status is BillStatus.LINKED
    assert w.card_id("3100") == druk_card != w.card_id(RCL)
    assert w.publisher.updates == []


def test_a_new_rcl_text_the_model_finds_unchanged_is_told_by_its_stages_alone() -> None:
    w = World()
    project = _followed_project(w)
    _new_text_stage(w, project, act_changed=True)
    w.llm.finds_no_changes = True

    report = w.run()

    assert (report.updates, report.reanalyzed) == (1, 1)
    _, change, _ = w.publisher.updates[0]
    assert change.new_stages and not change.content_changed


def test_the_druk_of_a_carded_project_read_alike_is_announced_by_its_number_alone() -> None:
    w = World()
    project = w.add_rcl_project()
    w.run()
    w.rcl.rm_numbers[RM] = project.id
    w.clock.advance(days=1)
    _druk_the_listing_does_not_link(w, project.title)
    _rewritten(w, w.gateway.files, print_url("3100"))
    w.llm.finds_no_changes = True

    report = w.run()

    assert (report.linked, report.reanalyzed) == (1, 1)
    bill, change, reply_to = w.publisher.updates[-1]
    assert (bill.number, reply_to) == ("3100", w.card_id(RCL))
    assert not change.content_changed


def _carded_druk(w: World, title: str, *, card: bool) -> None:
    """Druk 3100 of the project's bill, which the Sejm printed without naming the project."""
    druk = summary("3100", f"Rządowy {title[0].lower()}{title[1:]}")
    w.repo.upsert_summary(druk, now=w.clock.now())
    analysis = w.bill(RCL).analysis
    assert analysis is not None, "the project was analysed on the first run"
    w.repo.save_analysis(TERM, "3100", analysis)
    w.gateway.processes.append(druk)
    w.gateway.details["3100"] = detail(druk, START)
    if card:
        w.container.publishing_service(dry_run=False).publish_new(min_score=3, limit=10)


def _linked_by_hand(w: World) -> tuple[OutcomeStatus, str]:
    w.command(f"/link {RCL} to=3100")
    w.run(mode=RunMode.COMMANDS, discover=False, track=False, max_analyze=0, max_publish=0)
    (_, outcome), *_ = w.replier.replies
    return outcome.status, outcome.note or ""


def test_link_joins_a_project_and_the_druk_carded_beside_it() -> None:
    w = World()
    project = _followed_project(
        w, rcl_project(title="Projekt ustawy o zmianie ustawy o cudzoziemcach")
    )
    w.rcl.put(_handed_over(project, rm_number=None))
    w.run()
    w.clock.advance(days=1)
    _carded_druk(w, project.title, card=True)
    druk_card = w.card_id("3100")

    status, note = _linked_by_hand(w)

    stored = w.bill(RCL)
    assert status is OutcomeStatus.LINKED and "keeps its own card" in note
    assert stored.status is BillStatus.LINKED and stored.linked_number == "3100"
    assert stored.rcl is not None and stored.rcl.print_number == "3100"
    assert w.card_id("3100") == druk_card != w.card_id(RCL)


def test_link_gives_an_uncarded_druk_the_projects_thread() -> None:
    w = World()
    project = _followed_project(
        w, rcl_project(title="Projekt ustawy o zmianie ustawy o cudzoziemcach")
    )
    w.rcl.put(_handed_over(project, rm_number=None))
    w.run()
    w.clock.advance(days=1)
    _carded_druk(w, project.title, card=False)

    status, note = _linked_by_hand(w)

    assert status is OutcomeStatus.LINKED and "continues the thread" in note
    assert w.card_id("3100") == w.card_id(RCL)


def test_link_refuses_a_druk_as_the_entry() -> None:
    w = World()
    w.add_bill("3039", "Rządowy projekt ustawy o zmianie ustawy o cudzoziemcach")
    w.run()
    w.command("/link 3039 to=3100")

    w.run(mode=RunMode.COMMANDS, discover=False, track=False, max_analyze=0, max_publish=0)

    (_, outcome), *_ = w.replier.replies
    assert outcome.status is OutcomeStatus.ERROR and "RCL project or an RPW entry" in (
        outcome.note or ""
    )


def test_new_late_consultation_report_queues_review_once_without_an_opinion_notice() -> None:
    world = World(
        batch=True,
        batch_kinds=frozenset({"consultation_review"}),
        consultation_reviews_enabled=True,
    )
    old_report = rcl_document(990, "Raport z konsultacji.pdf")
    new_report = rcl_document(991, "Raport z konsultacji i opiniowania.pdf")
    old_folder = rcl_folder(990, "Projekt", old_report)
    existing = rcl_project(
        stages=(
            *rcl_project().stages,
            rcl_stage(8, "Komitet do Spraw Europejskich", "reached", old_folder),
        )
    )
    project = _followed_project(world, existing)
    assert not world.bill(RCL).review_work
    now = world.clock.now().date()
    next_folder = rcl_folder(990, "Projekt", old_report, new_report)
    world.add_rcl_project(
        _moved(
            project,
            *project.stages[:-1],
            rcl_stage(8, "Komitet do Spraw Europejskich", "reached", next_folder, modified=now),
            modified=now,
        )
    )

    report = world.run()
    (work,) = world.bill(RCL).review_work
    assert work.purpose == "consultation_review"
    assert report.consultation_results_posted == 0

    world.clock.advance(days=1)
    world.run()
    assert [item.memo_key for item in world.bill(RCL).review_work] == [work.memo_key]


def test_limited_consultation_rollout_delivers_new_report_through_the_normal_pipeline() -> None:
    extractor = FakeTextExtractor()
    world = World(
        analysis_model="gpt-6.1-sol",
        batch=True,
        batch_kinds=frozenset({"consultation_review"}),
        consultation_reviews_enabled=True,
        reader_attention="off",
        extractor=extractor,
    )
    project = _followed_project(world)
    now = world.clock.now()
    active = replace(
        world.container,
        settings=world.container.settings.model_copy(
            update={
                "consultation_reviews_after": now,
                "consultation_review_projects": frozenset({RCL}),
            }
        ),
        analysis_options_override=None,
    )
    report_file = rcl_document(998, "Raport z konsultacji publicznych.pdf", created=now.date())
    stage = rcl_stage(
        8,
        "Komitet do Spraw Europejskich",
        "reached",
        rcl_folder(998, "Projekt", report_file),
        modified=now.date(),
    )
    world.add_rcl_project(_moved(project, *project.stages[:-1], stage, modified=now.date()))
    raw = b"%PDF-consultation-results"
    extractor.by_content[raw] = "Pkt 1. Uwaga uwzględniona.\n" + "Opis przebiegu konsultacji. " * 80
    world.rcl.files[report_file.url] = raw
    item = finding()
    assert item.evidence is not None, "the consultation fixture cites a source"
    world.batch.secondary_script[(RCL, "consultation_review")] = review(
        item.model_copy(
            update={"evidence": item.evidence.model_copy(update={"document_id": "rcl/998"})}
        )
    )
    pipeline = active.pipeline(dry_run=False)
    opts = RunOptions(term=TERM, since=now - dt.timedelta(days=2), discover=False, wykaz=False)

    pipeline.run(opts)

    (work,) = world.bill(RCL).review_work
    assert work.partitioned_consultation
    assert len(world.batch.submitted) == 1
    world.batch.resolve()
    report = pipeline.run(opts)

    assert report.consultation_reviews_posted == 1
    publication = world.publication(RCL, PublicationKind.CONSULTATION_REVIEW)
    assert publication is not None and publication.status is PublicationStatus.SENT
    assert publication.ref and publication.ref.startswith(CONSULTATION_DELIVERY_PREFIX)
