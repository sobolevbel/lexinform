import datetime as dt
import re
from collections.abc import Callable

import httpx2 as httpx
import pytest

from lexinform.adapters.senat_html import (
    SenateClient,
    SenatePageError,
    parse_act,
    parse_committee,
    parse_listing,
)
from lexinform.errors import SenateActRefusedError, SenateUnavailableError
from lexinform.models import SenateCommittee, senate_title_matches
from tests.conftest import SENAT_FIXTURES

Handler = Callable[[httpx.Request], httpx.Response]

JAPAN = (
    "o ratyfikacji Umowy między Rzecząpospolitą Polską a Japonią o zabezpieczeniu społecznym,"
    " podpisanej w Tokio dnia 15 kwietnia 2026 r."
)
LISTING = "/prace/proces-legislacyjny-w-senacie/ustawy-uchwalone-przez-sejm/"
ACT_PATH = f"{LISTING}ustawy-uchwalone-przez-sejm/ustawa,2169.html"


def _fixture(name: str) -> str:
    return (SENAT_FIXTURES / name).read_text(encoding="utf-8")


def _site(pages: dict[str, str], requested: list[str] | None = None) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        if requested is not None:
            requested.append(request.url.path)
        text = pages.get(request.url.path)
        return httpx.Response(404) if text is None else httpx.Response(200, text=text)

    return handler


def _client(handler: Handler) -> SenateClient:
    return SenateClient(
        "https://senat.test", transport=httpx.MockTransport(handler), sleep=lambda s: None
    )


def _pages(act: str | None = None) -> dict[str, str]:
    return {
        LISTING: _fixture("lista.html"),
        ACT_PATH: act or _fixture("ustawa_2169.html"),
        "/prace/komisje-senackie/komisja,233.html": _fixture("komisja_233.html"),
        "/prace/komisje-senackie/komisja,231.html": _fixture("komisja_231.html"),
    }


def test_the_act_page_gives_the_print_the_committees_and_their_sitting() -> None:
    act = parse_act(_fixture("ustawa_2169.html"), "https://www.senat.gov.pl/x")

    assert (act.print_number, act.received) == ("849", dt.date(2026, 9, 18))
    assert [(c.id, c.name) for c in act.committees] == [
        (233, "Komisja Rodziny, Polityki Senioralnej i Społecznej"),
        (231, "Komisja Spraw Zagranicznych"),
    ]
    assert act.committee_sittings == (dt.date(2026, 9, 23),)


def test_continued_committee_work_preserves_every_date_and_does_not_announce_completion() -> None:
    act = parse_act(_fixture("ustawa_2170.html"), "https://www.senat.gov.pl/ustawa,2170.html")

    assert act.received == dt.date(2026, 9, 22)
    assert act.committee_sittings == (dt.date(2026, 10, 8), dt.date(2026, 10, 13))
    assert act.next_committee_sitting(dt.date(2026, 10, 11)) == dt.date(2026, 10, 13)
    assert not act.committees_done(dt.date(2026, 10, 11))
    assert not act.committees_done(dt.date(2026, 10, 14))


def test_a_committee_recommendation_is_completion_evidence() -> None:
    act = parse_act(_fixture("ustawa_2169.html"), "https://www.senat.gov.pl/x")

    assert act.committee_work_completed
    assert not act.committees_done(dt.date(2026, 9, 22))
    assert act.committees_done(dt.date(2026, 9, 24))


def test_one_committee_report_does_not_complete_the_other_referred_committees() -> None:
    html = _fixture("ustawa_2169.html").replace(" oraz 38. pos. Komisji Spraw Zagranicznych", "")

    act = parse_act(html, "https://www.senat.gov.pl/x")

    assert not act.committees_done(dt.date(2026, 9, 24))


@pytest.mark.parametrize(
    "decision",
    [
        "Decyzja komisji: kontynuacja prac",
        "Wniosek komisji: nie o przyjęcie ustawy",
        "Wniosek komisji: nieznany",
    ],
)
def test_a_missing_or_continued_committee_decision_is_not_completion(decision: str) -> None:
    html = _fixture("ustawa_2169.html").replace(
        "Wniosek komisji: o przyjęcie ustawy bez poprawek", decision
    )

    act = parse_act(html, "https://www.senat.gov.pl/x")

    assert not act.committees_done(dt.date(2026, 9, 24))


def test_a_committee_email_is_read_behind_either_obfuscation() -> None:
    blank = SenateCommittee(id=0, name="?")

    cloudflare = parse_committee(_fixture("komisja_233.html"), blank)
    script = parse_committee(_fixture("komisja_231.html"), blank)

    assert (cloudflare.name, cloudflare.email) == (
        "Komisja Rodziny, Polityki Senioralnej i Społecznej",
        "krpss@senat.gov.pl",
    )
    assert (script.name, script.email) == ("Komisja Spraw Zagranicznych", "ksz@senat.gov.pl")


def test_the_listing_gives_ten_acts_newest_first() -> None:
    rows = parse_listing(_fixture("lista.html"))

    assert len(rows) == 10
    assert rows[0][1].endswith("/ustawa,2169.html")
    assert senate_title_matches(rows[0][0], JAPAN)


def test_a_page_without_its_structure_is_an_error_not_an_empty_act() -> None:
    with pytest.raises(SenatePageError):
        parse_listing("<html><body>przebudowa</body></html>")
    with pytest.raises(SenatePageError):
        parse_act("<html><body>przebudowa</body></html>", "https://www.senat.gov.pl/x")


def test_the_act_is_found_by_its_final_title_with_every_committee_email() -> None:
    act = _client(_site(_pages())).find_act(JAPAN, passed_on=dt.date(2026, 9, 18))

    assert act is not None
    assert act.url == f"https://www.senat.gov.pl{ACT_PATH}"
    assert [c.email for c in act.committees] == ["krpss@senat.gov.pl", "ksz@senat.gov.pl"]


def test_an_act_of_that_title_received_before_the_vote_is_another_act() -> None:
    requested: list[str] = []

    act = _client(_site(_pages(), requested)).find_act(JAPAN, passed_on=dt.date(2026, 9, 19))

    assert act is None
    assert ACT_PATH in requested  # read, and turned down on its date


def test_titles_are_compared_across_the_dashes_and_prefixes_the_two_houses_use() -> None:
    assert senate_title_matches(
        "Ustawa o zmianie ustawy – Prawo wodne", "o zmianie ustawy - Prawo wodne"
    )
    assert senate_title_matches(
        "Ustawa – Przepisy wprowadzające ustawę o statusie osoby najbliższej",
        "Przepisy wprowadzające ustawę o statusie osoby najbliższej",
    )
    assert senate_title_matches(
        "Ustawa o zmianie ustawy o samorządach",
        "Senacki projekt ustawy o zmianie ustawy o samorządach",
    )
    assert not senate_title_matches(
        "Ustawa o zmianie ustawy – Prawo wodne", "o zmianie ustawy - Prawo oświatowe"
    )


@pytest.mark.parametrize(
    ("senate_title", "title_final"),
    [
        (
            "Ustawa o warunkach dopuszczalności powierzania pracy cudzoziemcom na terytorium"
            " Rzeczypospolitej",
            "o warunkach dopuszczalności powierzania pracy cudzoziemcom na terytorium"
            " Rzeczypospolitej Polskiej",
        ),
        (
            "Ustawa o wspieraniu rodziców w aktywności zawodowej oraz w wychowaniu dziecka"
            " – „Aktywny rodzic”",
            'o wspieraniu rodziców w aktywności zawodowej oraz w wychowaniu dziecka - "Aktywny'
            ' rodzic"',
        ),
        (
            "Ustawa o zmianie ustawy – Prawo o postępowaniu przed sądami administracyjnymi",
            "o zmianie ustawy - Prawo o postepowaniu przed sądami administracyjnymi.",
        ),
        (
            "Ustawa o ratyfikacji Umowy między Rzecząpospolitą Polską a Republiką Indonezji"
            " o wzajemnej pomocy prawnej w sprawach karnych, podpisanej w Warszawie dnia"
            " 19 września 2025 r.",
            "o ratyfikacji Umowy między Rzecząpospolitą Polską a Republiką Indonezji o wzajemnej"
            " pomocy prawnej w sprawach karnych, podpisanej w Warszawie, dnia 19 września 2025 r.",
        ),
        (
            "Ustawa o zmianie ustawy o drogach publicznych oraz niektórych innych ustaw",
            "o zmianie ustawy o drogach publicznych oraz o zmianie niektórych innych ustaw",
        ),
        (
            "Ustawa o zmianie ustaw w celu wsparcia zrównoważonego lotnictwa",
            "o zmianie niektórych ustaw w celu wsparcia zrównoważonego lotnictwa",
        ),
        (
            "Ustawa o zmianie ustawy – Prawo zamówień publicznych oraz ustawy o umowie koncesji"
            " na roboty budowlane lub usługi",
            "o zmianie ustawy - Prawo zamówień publicznych oraz ustawy o umowie koncesji na roboty"
            " budowalne lub usługi",
        ),
        (
            "Rozpatrzenie ustawy o zmianie ustawy o promowaniu wytwarzania energii elektrycznej"
            " w morskich farmach wiatrowych",
            "o zmianie ustawy o promowaniu wytwarzania energii elektrycznej w morskich farmach"
            " wiatrowych",
        ),
    ],
    ids=[
        "druk 949: title cut short",
        "druk 319: typographic quotes",
        "druk 1432: the Sejm's missing diacritic",
        "druk 2161: a comma",
        "druk 2551: «o zmianie» dropped",
        "druk 2822: «niektórych» dropped",
        "druk 1302: the Sejm's typo",
        "druk 811: «Rozpatrzenie ustawy»",
    ],
)
def test_titles_the_senate_cuts_or_retypes_still_match(senate_title: str, title_final: str) -> None:
    assert senate_title_matches(senate_title, title_final)


@pytest.mark.parametrize(
    ("senate_title", "title_final"),
    [
        (
            "Ustawa o zmianie ustawy o promowaniu wytwarzania energii elektrycznej w morskich"
            " farmach wiatrowych oraz niektórych innych ustaw",
            "o zmianie ustawy o promowaniu wytwarzania energii elektrycznej w morskich farmach"
            " wiatrowych",
        ),
        ("Ustawa o zmianie ustawy o podatku akcyzowym", "o zmianie ustawy o podatku dochodowym"),
        (
            "Ustawa o zmianie ustawy o Planie Strategicznym dla Wspólnej Polityki Rolnej na lata"
            " 2023–2027",
            "o zmianie ustawy o Planie Strategicznym dla Wspólnej Polityki Rolnej na lata"
            " 2023-2028",
        ),
        (
            "Ustawa o zmianie ustawy o cudzoziemcach",
            "o zmianie ustawy o cudzoziemcach oraz ustawy o Straży Granicznej",
        ),
    ],
    ids=["another act extends the title", "another tax", "another year", "a short title"],
)
def test_a_title_that_differs_in_what_it_names_is_another_act(
    senate_title: str, title_final: str
) -> None:
    assert not senate_title_matches(senate_title, title_final)


def test_an_act_listed_under_the_sejm_s_own_title_wins_over_an_earlier_retyped_one() -> None:
    pages = _pages()
    treaty = re.search(r"Ustawa o ratyfikacji Traktatu[^<]*", pages[LISTING])
    assert treaty is not None, "the listing fixture carries act 2168"
    pages[LISTING] = pages[LISTING].replace(
        treaty[0], "Ustawa " + JAPAN.replace(" w Tokio", " Tokio")
    )
    pages[f"{LISTING}ustawy-uchwalone-przez-sejm/ustawa,2168.html"] = _fixture(
        "ustawa_2169.html"
    ).replace("18 września 2026", "17 września 2026")

    act = _client(_site(pages)).find_act(JAPAN, passed_on=dt.date(2026, 9, 17))

    assert act is not None
    assert act.url == f"https://www.senat.gov.pl{ACT_PATH}"


def test_an_unreachable_site_is_an_outage() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(SenateUnavailableError):
        _client(down).find_act(JAPAN, passed_on=dt.date(2026, 9, 18))


def test_amendments_resolution_links_exact_print_in_paginated_sitting() -> None:
    first = "/prace/posiedzenia/tematy,670,1.html"
    second = "/prace/posiedzenia/tematy,670,2.html"
    base = "/download/gfx/senat/pl/senatuchwaly"

    def topic(number: str, href: str, day: int = 6) -> str:
        return f"""
        <div class="temat-posiedzenia">
          <div class="temat"><h3>Ustawa o zmianie ustawy</h3></div>
          <div class="kolor">Senat w dniu {day} listopada 2026 r. wprowadził poprawki</div>
          <div class="druki-sejmowe"><a>{number}</a></div>
          <div class="uchwaly"><a href="{href}"></a></div>
        </div>
        """

    pages = {
        "/prace/posiedzenia/": f"""
        <div class="container-posiedzenia">
          <div class="date-container">4, 5 i 6 listopada 2026 r.</div>
          <a class="headline-anchor" href="{first}"></a>
        </div>
        """,
        first: topic("3141", f"{base}/5958/plik/895uch.pdf")
        + f'<a class="next-page" href="{second}"></a>',
        second: topic("3157", f"{base}/5957/plik/893uch.pdf")
        + topic("3157", f"{base}/5956/plik/892uch.pdf", day=5),
    }
    client = SenateClient("https://senat.test", transport=httpx.MockTransport(_site(pages)))
    try:
        adopted = dt.date(2026, 11, 6)
        assert client.amendment_resolution("3141", adopted) == (
            "Ustawa o zmianie ustawy",
            f"https://www.senat.gov.pl{base}/5958/plik/895uch.pdf",
        )
        assert client.amendment_resolution("3157", adopted) == (
            "Ustawa o zmianie ustawy",
            f"https://www.senat.gov.pl{base}/5957/plik/893uch.pdf",
        )
        assert client.amendment_resolution("315", adopted) is None
    finally:
        client.close()


def test_only_a_refused_act_page_reports_an_act_specific_failure() -> None:
    client = _client(lambda request: httpx.Response(403))

    with pytest.raises(SenateActRefusedError, match="HTTP 403"):
        client.read_act(f"https://www.senat.gov.pl{ACT_PATH}")
    with pytest.raises(SenateUnavailableError, match="HTTP 403") as listing:
        client.find_act(JAPAN, passed_on=dt.date(2026, 9, 18))
    assert type(listing.value) is SenateUnavailableError
