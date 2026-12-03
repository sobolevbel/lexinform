"""After the Sejm: the act in Dziennik Ustaw (ELI API) and the day it enters into force."""

import logging
from zoneinfo import ZoneInfo

from lexinform.errors import ServiceUnavailableError
from lexinform.models import (
    ActInfo,
    Bill,
    CheckAspect,
    ProcessDetail,
    PublicationKind,
    PublicationStatus,
)
from lexinform.ports import BillRepository, Clock, EliGateway
from lexinform.services.posting import Poster
from lexinform.services.tracking_result import TrackingResult

log = logging.getLogger(__name__)


class ActWatcher:
    """Announces the Dziennik Ustaw publication once and reminds on the entry-into-force day."""

    def __init__(
        self,
        eli: EliGateway | None,
        repo: BillRepository,
        clock: Clock,
        poster: Poster,
        *,
        channel_id: str,
        local_tz: ZoneInfo,
        in_force_reminders: bool,
    ) -> None:
        self._eli = eli
        self._repo = repo
        self._clock = clock
        self._poster = poster
        self._channel_id = channel_id
        self._local_tz = local_tz
        self._in_force_reminders = in_force_reminders

    def check(
        self, bill: Bill, detail: ProcessDetail, result: TrackingResult, *, publish: bool
    ) -> None:
        """Once the process carries an ELI, fetch the act and announce the publication once."""
        self.fetch(bill, detail)
        if publish:
            self.announce(bill, detail, result)

    def due(self, bill: Bill, detail: ProcessDetail) -> bool:
        """The process names an act, it is stored, and the channel has not been told it yet."""
        if self._eli is None or not detail.eli:
            return False
        fresh = self._repo.get(bill.term, bill.number) or bill
        return fresh.act is not None and not self._poster.posted(
            bill, PublicationKind.ACT_PUBLISHED
        )

    def announce(self, bill: Bill, detail: ProcessDetail, result: TrackingResult) -> None:
        if not self.due(bill, detail):
            return
        fresh = self._repo.get(bill.term, bill.number) or bill
        result.count_post(self._poster.act_published(fresh), "acts_published")

    def fetch(self, bill: Bill, detail: ProcessDetail) -> None:
        """Read and store the act the process's ELI names, when it is new or still undated."""
        if self._eli is None or not detail.eli:
            return
        act = bill.act
        if act is None or act.entry_into_force is None or detail.eli != act.eli:
            try:
                fetched = self.lookup(detail.eli)
            except ServiceUnavailableError:
                self._repo.record_check(
                    bill.term,
                    bill.number,
                    CheckAspect.ACT,
                    at=self._clock.now(),
                    ok=False,
                    outage=True,
                )
                raise
            except Exception:
                self._repo.record_check(
                    bill.term, bill.number, CheckAspect.ACT, at=self._clock.now(), ok=False
                )
                raise
            self._repo.record_check(
                bill.term,
                bill.number,
                CheckAspect.ACT,
                at=self._clock.now(),
                ok=fetched is not None,
            )
            if fetched is None:
                log.info("druk %s: act %s not in the ELI API yet", bill.number, detail.eli)
                return
            if fetched.entry_into_force is not None or act is None or detail.eli != act.eli:
                act = fetched
                self._repo.save_act(bill.term, bill.number, act)
                log.info(
                    "druk %s published as %s, in force %s",
                    bill.number,
                    act.display_address,
                    act.entry_into_force,
                )

    def lookup(self, eli: str) -> ActInfo | None:
        return self._eli.get_act(eli) if self._eli is not None else None

    def remind_in_force(self, result: TrackingResult) -> None:
        """One reply on the day the act enters into force (Warsaw time).

        An act that was already in force when we first read it gets none: the publication notice
        said "in force since …" itself.
        """
        if not self._in_force_reminders:
            return
        today = self._clock.now().astimezone(self._local_tz).date()
        for bill in self._repo.list_due_in_force(self._channel_id, today=today):
            act = bill.act
            if act is None or act.entry_into_force is None:
                continue
            if act.already_in_force_when_fetched:
                self._poster.record(bill, PublicationKind.IN_FORCE, PublicationStatus.SKIPPED)
                continue
            if self._poster.posted(bill, PublicationKind.IN_FORCE):
                continue
            try:
                result.count_post(self._poster.in_force(bill, today=today), "in_force_posted")
            except ServiceUnavailableError as exc:
                result.abort(exc, failed=True)
                return
