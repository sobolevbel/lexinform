"""Public consultations: the deadline reminder and the notice that the opinions were published."""

import datetime as dt

from lexinform.adapters.telegram_format import MessageFormatter
from lexinform.models import PublicationKind, PublicationStatus
from tests.fakes import make_analysis
from tests.harness import COMMITTEE_STAGES, REFERRED, RPW, World, submission


def test_reminder_is_posted_three_days_before_the_deadline() -> None:
    w = World()  # clock: 2026-09-07
    w.gateway.submissions.append(submission(consultation_end=dt.date(2026, 9, 20)))
    first = w.run()
    w.clock.advance(days=10)  # 2026-09-17: three days left

    report = w.run()

    assert first.consultation_reminders == 0
    assert report.consultation_reminders == 1
    bill, reply_to, today = w.publisher.consultations[0]
    assert (bill.number, reply_to, today) == (RPW, w.card_id(RPW), dt.date(2026, 9, 17))


def test_reminder_renders_the_countdown() -> None:
    w = World()
    w.gateway.submissions.append(submission(consultation_end=dt.date(2026, 9, 20)))
    w.run()
    bill = w.bill(RPW)

    ahead = MessageFormatter("ru").consultation_deadline(bill, today=dt.date(2026, 9, 17)).text
    last_day = MessageFormatter("ru").consultation_deadline(bill, today=dt.date(2026, 9, 20)).text

    assert "Консультации заканчиваются — RPW/29075/2026" in ahead
    assert "до 20 сент 2026 · осталось дней: 3" in ahead
    assert "#консультации #важность5 #легализация #RPW_29075_2026" in ahead
    assert "сегодня последний день" in last_day


def test_reminder_is_posted_once_and_never_late() -> None:
    w = World()
    w.gateway.submissions.append(submission(consultation_end=dt.date(2026, 9, 20)))
    w.run()
    w.clock.advance(days=10)
    w.run()

    w.clock.advance(days=1)
    next_day = w.run()
    w.clock.advance(days=5)  # 2026-09-23: a consultation that ended two days ago appears
    w.gateway.submissions.append(
        submission(number="RPW/1/2026", consultation_end=dt.date(2026, 9, 21))
    )
    late = w.run()

    assert next_day.consultation_reminders == 0
    assert late.consultation_reminders == 0
    assert len(w.publisher.consultations) == 1


def test_failed_reminder_is_retried_next_run() -> None:
    w = World()  # clock: 2026-09-07
    w.gateway.submissions.append(submission(consultation_end=dt.date(2026, 9, 11)))
    w.run()  # four days ahead: not due yet
    w.publisher.fail_on = {RPW}
    w.clock.advance(days=1)  # three days ahead: due

    failed = w.run()
    w.publisher.fail_on = set()
    w.clock.advance(days=1)
    retried = w.run()

    assert failed.consultation_reminders == 0 and failed.errors
    assert retried.consultation_reminders == 1
    assert len(w.publisher.consultations) == 1


def test_published_opinions_of_a_numbered_print_are_announced_once() -> None:
    w = World()
    w.add_bill("3039", "Projekt ustawy o cudzoziemcach")
    w.gateway.submissions.append(submission(number="RPW/26666/2026", print_number="3039"))
    first = w.run()
    w.gateway.submissions[0] = submission(
        number="RPW/26666/2026", print_number="3039", consultation_results=True
    )
    w.clock.advance(days=1)

    report = w.run()
    w.clock.advance(days=1)
    again = w.run()

    assert first.consultation_results_posted == 0
    assert report.consultation_results_posted == 1
    bill, reply_to = w.publisher.consultation_results[0]
    assert (bill.number, reply_to) == ("3039", w.card_id("3039"))
    assert bill.submission is not None and bill.submission.consultation_results
    assert again.consultation_results_posted == 0 and len(w.publisher.consultation_results) == 1


def test_failed_results_notice_is_retried_on_the_next_run() -> None:
    w = World()
    w.add_bill("3039", "Projekt ustawy o cudzoziemcach")
    w.gateway.submissions.append(submission(number="RPW/26666/2026", print_number="3039"))
    w.run()
    w.gateway.submissions[0] = submission(
        number="RPW/26666/2026", print_number="3039", consultation_results=True
    )
    w.publisher.fail_on = {"3039"}
    w.clock.advance(days=1)
    failed = w.run()
    w.publisher.fail_on = set()
    w.clock.advance(days=1)

    retried = w.run()

    assert (failed.consultation_results_posted, retried.consultation_results_posted) == (0, 1)
    assert len(w.publisher.consultation_results) == 1
    pub = w.publication("3039", PublicationKind.CONSULTATION_RESULTS)
    assert pub is not None and (pub.status, pub.attempts) == (PublicationStatus.SENT, 1)


def test_results_notice_links_the_consultation_page() -> None:
    w = World()
    w.add_bill("3039", "Projekt ustawy o cudzoziemcach")
    w.gateway.submissions.append(
        submission(number="RPW/26666/2026", print_number="3039", consultation_results=True)
    )
    w.run()

    text = MessageFormatter("ru").consultation_results(w.bill("3039")).text

    assert "Опубликованы мнения из консультаций — druk nr 3039" in text
    assert "NrProjektu=RPW/26666/2026" in text


def test_pre_print_bill_discovered_with_published_opinions_gets_no_notice() -> None:
    w = World()
    w.gateway.submissions.append(submission(consultation_results=True))

    report = w.run()

    assert (report.published, report.consultation_results_posted) == (1, 0)


def test_pre_print_bill_gets_the_notice_when_its_opinions_appear() -> None:
    w = World()
    w.gateway.submissions.append(submission())
    w.run()
    w.gateway.submissions[0] = submission(consultation_results=True)
    w.clock.advance(days=1)

    report = w.run()

    assert report.consultation_results_posted == 1
    assert w.publisher.consultation_results[0][0].number == RPW


def test_a_failed_card_edit_does_not_cost_the_reminder() -> None:
    """The card refresh is cosmetic and comes last; the reminder has three days behind it and the
    next run is twelve hours away. An outage on the edit used to abort the phase before both."""
    w = World()
    w.gateway.submissions.append(submission(consultation_end=dt.date(2026, 9, 20)))
    w.add_bill("3039", "Projekt ustawy o cudzoziemcach", stages=REFERRED)
    w.run()
    w.clock.advance(days=10)  # 2026-09-17: three days left for the consultation
    w.set_stages("3039", COMMITTEE_STAGES)  # ... and another bill's card has drifted
    w.touch("3039", dt.datetime(2026, 9, 16, 9, tzinfo=dt.UTC))
    w.publisher.outage_on_edit.add("3039")

    report = w.run()

    assert report.consultation_reminders == 1
    assert any("tracking: Telegram" in e for e in report.errors)


def test_a_bill_without_a_card_is_not_told_its_opinions_were_published() -> None:
    """Every reply hangs under a card. A bill the model rejected has none, so the notice has
    nothing to reply to and nothing to say — and must not leave a `pending` row behind either."""
    w = World(llm_script={"3039": make_analysis(relevant=False, score=1)})
    w.add_bill("3039", "Projekt ustawy o cudzoziemcach")
    w.gateway.submissions.append(submission(number="RPW/26666/2026", print_number="3039"))
    w.run()
    w.gateway.submissions[0] = submission(
        number="RPW/26666/2026", print_number="3039", consultation_results=True
    )
    w.clock.advance(days=1)

    report = w.run()

    assert (report.consultation_results_posted, w.publisher.consultation_results) == (0, [])
    assert w.publication("3039", PublicationKind.CONSULTATION_RESULTS) is None


def test_disabled_delivery_queues_consultation_results_until_publishing_resumes() -> None:
    w = World()
    w.add_bill("3039", "Projekt ustawy o cudzoziemcach")
    w.gateway.submissions.append(submission(number="RPW/26666/2026", print_number="3039"))
    w.run()
    w.gateway.submissions[0] = submission(
        number="RPW/26666/2026", print_number="3039", consultation_results=True
    )
    w.clock.advance(days=1)

    report = w.run(publish=False)
    notice = w.publication("3039", PublicationKind.CONSULTATION_RESULTS)
    assert notice is not None and notice.status is PublicationStatus.QUEUED
    assert notice.delivery is not None and w.publisher.consultation_results == []
    w.clock.advance(days=1)
    later = w.run()

    assert report.consultation_results_posted == 0
    notice = w.publication("3039", PublicationKind.CONSULTATION_RESULTS)
    assert notice is not None and notice.status is PublicationStatus.SENT
    assert later.consultation_results_posted == 1
    assert w.run().consultation_results_posted == 0


def test_survey_appears_after_card_and_moves_once() -> None:
    w = World()
    w.gateway.submissions.append(submission(public_consultation=False))
    w.run()
    w.clock.advance(days=1)
    w.gateway.submissions[0] = submission()
    w.run()
    w.run()
    assert len(w.publisher.updates) == 1
    assert w.publisher.updates[0][1].consultation_opened
    w.gateway.submissions[0] = submission(consultation_end=dt.date(2026, 10, 5))
    w.run()
    w.run()
    assert len(list(w.publisher.updates)) == 2
    bill, change, reply = w.publisher.updates[-1]
    assert reply == w.card_id(RPW)
    assert change.previous_deadline == dt.date(2026, 9, 30)
    text = MessageFormatter().status_update(bill, change, today=dt.date(2026, 9, 8)).text
    assert "30 сент" in text and "5 окт" in text and "opiniowanie.sejm.gov.pl" in text


def test_survey_opens_on_start_even_without_an_api_change() -> None:
    w = World()
    w.gateway.submissions.append(submission(consultation_start=dt.date(2026, 9, 8)))
    w.run()
    bill = w.bill(RPW)
    for lang in ("ru", "en"):
        text = MessageFormatter(lang).new_bill(bill, None, today=dt.date(2026, 9, 7)).text
        assert "opiniowanie.sejm.gov.pl" not in text
        assert ("начнётся" if lang == "ru" else "opens on") in text
    assert not w.publisher.updates
    w.clock.advance(days=1)
    w.run()
    w.run()
    assert len(w.publisher.updates) == 1
