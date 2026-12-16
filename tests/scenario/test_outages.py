"""An outage of an external system ends its phase with a clear error and never crashes the run,
and it never burns the per-bill budget of attempts either: what failed because the Sejm, the model
or Telegram was down must be tried again on the next run, and exactly once."""

from datetime import datetime, timedelta

import httpx2 as httpx
import pytest

from lexinform.adapters.sejm_api import SejmApiClient
from lexinform.errors import LlmUnavailableError, SejmApiUnavailableError
from lexinform.models import BillStatus, PublicationStatus, RunMode
from tests.harness import RPW, TERM, World, submission, submission_url


def test_sejm_api_down_during_discovery_is_reported_not_raised() -> None:
    w = World()
    w.gateway.outages.add("iter_processes")

    report = w.run()

    assert not report.ok
    assert report.sejm_discovery_unavailable
    assert report.errors == ["discovery: Sejm API unavailable: iter_processes: connection refused"]
    assert w.notifier.calls[-1][0] is report


def test_collect_applies_a_finished_batch_without_resolving_the_current_term() -> None:
    w = World(batch=True)
    w.add_bill("3039", "Projekt ustawy o cudzoziemcach")
    w.run(rcl=False)
    assert w.bill("3039").status is BillStatus.BATCH_PENDING
    w.batch.resolve()
    w.gateway.calls.clear()
    w.gateway.outages.add("list_terms")

    report = w.run(mode=RunMode.COLLECT, discover=False, term=None, rcl=False, wykaz=False)

    assert report.ok
    assert "list_terms" not in w.gateway.calls
    assert w.bill("3039").status is BillStatus.ANALYZED
    assert report.published == 1


def test_bills_discovery_continues_when_processes_return_503(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    w = World()
    w.add_bill("3038", "Projekt ustawy o cudzoziemcach")
    assert w.run(rcl=False).discovery_ok
    watermark = w.repo.last_discovery_started_at()
    w.clock.advance(days=2)
    w.add_bill("3039", "Projekt ustawy o obywatelstwie polskim")
    sub = submission(date_of_receipt=w.clock.now().date() - timedelta(days=1))
    w.gateway.submissions.append(sub)
    w.gateway.files[submission_url()] = b"%PDF"
    requests: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path == "/sejm/term":
            return httpx.Response(200, html="<html>Request Rejected</html>")
        if request.url.path != "/sejm/term10/bills":
            return httpx.Response(503)
        return httpx.Response(
            200,
            json=[
                {
                    "number": sub.number,
                    "title": sub.title,
                    "applicantType": "DEPUTIES",
                    "dateOfReceipt": str(sub.date_of_receipt),
                }
            ],
        )

    client = SejmApiClient(transport=httpx.MockTransport(respond), sleep=lambda _seconds: None)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(w.gateway, "list_terms", client.list_terms)
            patch.setattr(w.gateway, "iter_processes", client.iter_processes)
            patch.setattr(w.gateway, "iter_bills", client.iter_bills)
            partial = w.run(term=None, since=None)
    finally:
        client.close()

    assert (
        requests == ["/sejm/term"] * 4 + ["/sejm/term10/processes"] * 4 + ["/sejm/term10/bills"] * 2
    )
    assert partial.errors == [
        "discovery: Sejm API unavailable: GET /sejm/term10/processes: HTTP 503 after 4 attempts"
    ]
    assert partial.term == TERM
    assert "GET /sejm/term: invalid JSON after 4 attempts (HTTP 200" in caplog.text
    assert "text/html" in caplog.text
    assert not partial.discovery_ok
    assert (partial.pre_print_discovered, partial.published) == (1, 1)
    assert w.bill(RPW).submission is not None
    assert w.repo.get(TERM, "3039") is None
    assert w.repo.last_discovery_started_at() == watermark

    recovered = w.run(term=None, since=None)

    assert recovered.discovery_ok
    assert not recovered.sejm_discovery_unavailable
    assert (recovered.discovered, recovered.pre_print_discovered, recovered.published) == (1, 0, 1)
    assert w.repo.last_discovery_started_at() == w.clock.now()


def test_sejm_api_down_during_analysis_keeps_the_attempts() -> None:
    w = World()
    w.add_bill("3039", "Projekt ustawy o cudzoziemcach")
    w.gateway.outages.add("get_process")

    report = w.run()

    assert any("analysis: Sejm API unavailable" in e for e in report.errors)
    bill = w.bill("3039")
    assert (bill.analysis_attempts, bill.status) == (0, BillStatus.ANALYSIS_PENDING)
    assert w.llm.contexts == []


def test_llm_down_stops_the_phase_without_consuming_attempts() -> None:
    w = World(
        llm_script={
            "3039": LlmUnavailableError("RateLimitError: 429"),
            "3040": LlmUnavailableError("x"),
        }
    )
    w.add_bill("3039", "Projekt ustawy o cudzoziemcach")
    w.add_bill("3040", "Projekt ustawy o obywatelstwie polskim")

    report = w.run()

    assert report.errors == ["analysis: LLM API unavailable: RateLimitError: 429"]
    assert [w.bill(n).analysis_attempts for n in ("3039", "3040")] == [0, 0]
    assert len(w.llm.contexts) == 1  # stopped after the first outage


def test_telegram_down_marks_the_post_failed_and_stops_publishing() -> None:
    w = World()
    w.add_bill("3039", "Projekt ustawy o cudzoziemcach")
    w.add_bill("3040", "Projekt ustawy o obywatelstwie polskim")
    w.publisher.outage_on = {"3039", "3040"}

    report = w.run()

    assert report.errors == [
        "publishing: Telegram API unavailable: sendMessage: ConnectError after 3 attempts"
    ]
    first = w.publication("3039")
    assert first is not None and first.status is PublicationStatus.FAILED
    assert w.publication("3040") is None  # not even attempted


def test_sejm_api_down_while_completing_the_card_leaves_no_pending_row() -> None:
    w = World()
    w.add_bill("3039", "Projekt ustawy o cudzoziemcach")
    w.run(max_publish=0)  # discovered and analysed, the card still to be sent
    w.gateway.outages.add("find_submission")  # the consultation dates are read just before the post

    report = w.run()

    assert any(e.startswith("publishing: Sejm API unavailable") for e in report.errors)
    assert w.publication("3039") is None  # no pending row that would turn into `unknown`
    w.gateway.outages.clear()
    assert w.run().published == 1


def test_sejm_api_down_fetching_the_print_stops_publishing_instead_of_posting_without_a_pdf() -> (
    None
):
    """`_safe_print` used to swallow every exception, `ServiceUnavailableError` included, so an
    outage while fetching the print's files was indistinguishable from a genuinely missing print
    (`main_pdf` absent) and the card went out anyway, silently missing its document links."""
    w = World()
    w.add_bill("3039", "Projekt ustawy o cudzoziemcach")
    w.run(max_publish=0)  # discovered and analysed, the card still to be sent
    w.gateway.outages.add("get_print")

    report = w.run()

    assert any(e.startswith("publishing: Sejm API unavailable") for e in report.errors)
    assert w.publication("3039") is None  # no pending row, and no card sent without its PDF
    w.gateway.outages.clear()
    assert w.run().published == 1


def test_telegram_outages_do_not_use_up_the_retries_of_a_post() -> None:
    w = World()
    w.add_bill("3039", "Projekt ustawy o cudzoziemcach")
    w.publisher.outage_on = {"3039"}
    for _ in range(3):  # a day of the bot being kicked out: three runs, three outages
        w.run()
    w.publisher.outage_on = set()

    report = w.run()

    assert report.published == 1
    card = w.publication("3039")
    assert card is not None and (card.status, card.attempts) == (PublicationStatus.SENT, 0)


def test_publishing_resumes_without_duplicates_when_telegram_is_back() -> None:
    w = World()
    w.add_bill("3039", "Projekt ustawy o cudzoziemcach")
    w.add_bill("3040", "Projekt ustawy o obywatelstwie polskim")
    w.publisher.outage_on = {"3039", "3040"}
    w.run()
    w.publisher.outage_on = set()

    report = w.run()

    assert report.published == 2
    assert len(w.publisher.new_bills) == 2


def test_unexpected_bug_in_a_phase_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    w = World()

    def bug(term: int, since: datetime, *, pre_print: bool = True) -> None:
        raise KeyError("oops")

    monkeypatch.setattr(w.discovery, "discover", bug)

    report = w.run(expect_bugs=True)

    assert report.errors == ["discovery failed: KeyError: 'oops'"]


def test_exhausted_sejm_budget_keeps_discovery_watermark_for_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = World()
    w.add_bill("3039", "Projekt ustawy o cudzoziemcach")
    assert w.run().ok
    watermark = w.repo.last_discovery_started_at()
    w.clock.advance(days=2)
    w.add_bill("3040", "Projekt ustawy o obywatelstwie polskim")

    def unavailable(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("upstream stalled")

    client = SejmApiClient(transport=httpx.MockTransport(unavailable), max_retries=0)
    try:
        for _ in range(3):
            with pytest.raises(SejmApiUnavailableError):
                client.list_terms()
        with monkeypatch.context() as patch:
            patch.setattr(w.gateway, "iter_processes", client.iter_processes)
            report = w.run()
        assert not report.ok
        assert any("budget exhausted" in error for error in report.errors)
        assert w.repo.last_discovery_started_at() == watermark
        assert w.repo.get(10, "3040") is None
        assert w.bill("3039").analysis_attempts == 0
    finally:
        client.close()

    assert w.run().published == 1
    assert w.repo.last_discovery_started_at() == w.clock.now()
    assert len(w.publisher.new_bills) == 2


@pytest.mark.parametrize("workers", [1, 4])
def test_source_recovery_uses_independent_success_times(workers: int) -> None:
    w = World(workers=workers)
    baseline = w.clock.now()
    w.run(since=None)
    w.clock.advance(days=2)
    w.rcl.outages.add("list_projects")
    partial = w.run(since=None)
    assert partial.discovery_sources["sejm"] and not partial.discovery_sources["rcl"]
    assert not partial.discovery_ok
    w.clock.advance(days=2)
    w.rcl.outages.clear()
    w.gateway.outages.add("iter_processes")
    recovery = w.run(since=None)
    assert recovery.since == partial.started_at - timedelta(days=1)
    assert recovery.rcl_since == baseline - timedelta(days=1)
    assert not recovery.discovery_sources["sejm"] and recovery.discovery_sources["rcl"]
    w.repo.prune_runs(before=w.clock.now() + timedelta(days=1))
    w.gateway.outages.clear()
    final = w.run(since=None)
    assert final.since == recovery.since
    assert final.rcl_since == recovery.started_at - timedelta(days=1)
    assert final.discovery_ok
