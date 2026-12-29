"""The act in the Senate: the card names the committees that took it, their e-mail and their day."""

import datetime as dt

import pytest

from lexinform.adapters.telegram_format import MessageFormatter
from lexinform.models import SenateAct, SenateCommittee, Stage, next_phase
from tests.harness import COMMITTEE_STAGES, World

ACT_URL = "https://www.senat.gov.pl/prace/proces-legislacyjny-w-senacie/ustawa,2169.html"


PASSED = (
    *COMMITTEE_STAGES,
    Stage(
        stage_name="III czytanie na posiedzeniu Sejmu",
        stage_type="SejmReading",
        date=dt.date(2026, 9, 4),
        decision="uchwalono",
    ),
    Stage(stage_name="Uchwalono", stage_type="End"),
)


def _passed() -> World:
    """A followed bill the Sejm passed on 2026-09-04, seen on 2026-09-07."""
    w = World()
    w.add_bill("3039", "Projekt ustawy o cudzoziemcach", stages=COMMITTEE_STAGES)
    w.run()
    w.set_stages("3039", PASSED)
    w.touch("3039", dt.datetime(2026, 9, 6, 9, tzinfo=dt.UTC), passed=True)
    w.run()
    return w


def _act(**overrides: object) -> SenateAct:
    fields: dict[str, object] = dict(
        url=ACT_URL,
        title="Ustawa o cudzoziemcach",
        print_number="849",
        received=dt.date(2026, 9, 5),
        committees=(
            SenateCommittee(
                id=228, name="Komisja Praw Człowieka i Praworządności", email="kpcp@senat.gov.pl"
            ),
        ),
    )
    return SenateAct.model_validate(fields | overrides)


def _card(w: World) -> str:
    message, _ = w.publisher.edited[-1]
    return message.text


def test_an_unlisted_act_keeps_the_committee_and_route_unconfirmed() -> None:
    w = _passed()

    card = _card(w)

    assert "маршруте подачи пока не подтверждены" in card
    assert "профильную комиссию" not in card
    assert w.bill("3039").senate is None


def test_the_card_names_the_committee_its_email_and_the_day_it_meets() -> None:
    w = _passed()
    w.senate.put("o cudzoziemcach", _act(committee_sittings=(dt.date(2026, 9, 9),)))

    w.run()

    card = _card(w)
    assert (
        'направить мнение в комиссию Сената — <a href="https://www.senat.gov.pl/prace/'
        'komisje-senackie/komisja,228.html">Komisja Praw Człowieka i Praworządności</a>'
        " (kpcp@senat.gov.pl) до заседания 9 сент 2026"
        " (на польском, с номером сенатского druk nr 849)"
        f' · <a href="{ACT_URL}">закон на сайте Сената</a>'
    ) in card
    assert w.bill("3039").senate == _act(committee_sittings=(dt.date(2026, 9, 9),))


def test_the_stored_page_is_read_again_rather_than_looked_up() -> None:
    w = _passed()
    w.senate.put("o cudzoziemcach", _act())
    w.run()
    w.senate.calls.clear()

    w.run()

    assert w.senate.calls == [f"read {ACT_URL}"]


def test_once_the_committees_have_reported_the_card_invites_nothing_more() -> None:
    w = _passed()
    w.senate.put(
        "o cudzoziemcach",
        _act(committee_sittings=(dt.date(2026, 9, 8),), committee_work_completed=True),
    )
    w.clock.advance(days=2)  # 2026-09-09

    w.run()

    card = _card(w)
    assert "комиссии Сената уже рассмотрели закон, дальше голосование Сената" in card
    assert "kpcp@senat.gov.pl" not in card


def test_a_past_sitting_without_a_report_does_not_close_the_committee_window() -> None:
    w = _passed()
    w.senate.put("o cudzoziemcach", _act(committee_sittings=(dt.date(2026, 9, 8),)))
    w.clock.advance(days=2)

    w.run()

    assert "kpcp@senat.gov.pl" in _card(w)
    assert "комиссии Сената уже рассмотрели закон" not in _card(w)


@pytest.mark.parametrize("urgent, days", [(False, 30), (True, 14)])
def test_senate_receipt_sets_the_exact_deadline_and_prevents_early_silence(
    urgent: bool, days: int
) -> None:
    w = _passed()
    w.clock.advance(days=8)
    if urgent:
        w.touch("3039", w.clock.now(), urgency_status="URGENT")
    w.senate.put("o cudzoziemcach", _act(received=dt.date(2026, 9, 15)))
    w.run()
    bill = w.bill("3039")
    deadline = dt.date(2026, 9, 15) + dt.timedelta(days=days)

    phase = next_phase(bill, today=deadline - dt.timedelta(days=3))
    after = next_phase(bill, today=deadline + dt.timedelta(days=1))

    assert phase is not None and phase.key == "senate"
    assert phase.deadline == deadline and phase.deadline_exact
    assert after is not None and after.key == "president_after_senate_silence"


def test_an_older_act_of_the_same_title_is_not_taken_for_this_one() -> None:
    w = _passed()  # passed on 2026-09-04
    w.senate.put("o cudzoziemcach", _act(received=dt.date(2026, 6, 1)))

    w.run()

    assert w.bill("3039").senate is None


def test_the_senate_being_down_stops_only_its_own_part() -> None:
    w = _passed()
    w.senate.outage = True

    report = w.run()

    assert any(e.startswith("tracking: senate: ") for e in report.errors)
    assert "маршруте подачи пока не подтверждены" in _card(w)


def test_a_known_senate_act_without_contacts_links_the_act_and_its_print() -> None:
    w = _passed()
    w.senate.put("o cudzoziemcach", _act(committees=()))
    w.run()

    assert f'<a href="{ACT_URL}">закон на сайте Сената (сенатский druk nr 849)</a>' in _card(w)


@pytest.mark.parametrize("urgent, exact", [(False, False), (True, True)])
def test_senate_silence_keeps_the_procedure_and_receipt_certainty(
    urgent: bool, exact: bool
) -> None:
    w = _passed()
    bill = w.bill("3039")
    bill = bill.model_copy(
        update={
            "summary": bill.summary.model_copy(
                update={"urgency_status": "URGENT" if urgent else "NORMAL"}
            ),
            "senate": _act() if exact else None,
        }
    )

    text = MessageFormatter("ru").new_bill(bill, None, today=dt.date(2026, 10, 20)).text

    assert f"в срок ({14 if urgent else 30} дн.)" in text
    assert f"({7 if urgent else 21} дн. на решение с момента передачи)" in text
    assert "Передача пока не подтверждена" in text
    assert ("Дата поступления в Сенат не подтверждена" in text) is not exact
    assert "закон у Президента" not in text


def test_a_refused_senate_act_does_not_stop_the_next_act_from_being_updated() -> None:
    w = _passed()
    w.add_bill("3040", "Projekt ustawy o Karcie Polaka", stages=COMMITTEE_STAGES)
    w.clock.advance(days=1)
    w.touch("3040", w.clock.now())
    w.run()
    w.set_stages("3040", PASSED)
    w.clock.advance(days=1)
    w.touch("3040", w.clock.now(), passed=True)
    other_url = ACT_URL.replace("2169", "2170")
    previous = _act()
    other = _act(url=other_url, title="Ustawa o Karcie Polaka", print_number="850")
    w.senate.put("o cudzoziemcach", previous)
    w.senate.put("o Karcie Polaka", other)
    w.run()
    w.run()
    assert w.bill("3039").senate == previous
    assert w.bill("3040").senate == other
    w.senate.refused_urls.add(ACT_URL)
    w.senate.calls.clear()
    updated = other.model_copy(update={"committee_sittings": (dt.date(2026, 9, 10),)})
    w.senate.put("o Karcie Polaka", updated)

    report = w.run()

    assert w.senate.calls == [f"read {ACT_URL}", f"read {other_url}"]
    assert any("senate: druk 3039:" in error for error in report.errors)
    assert w.bill("3039").senate == previous
    assert w.bill("3040").senate == updated
