"""Government projects followed on RCL: stage progress, consultation news, new text versions,
the hand-over to the Sejm and, once the druk exists, the link that continues the thread.

An RCL outage stops only this part of the tracking phase: the Sejm side of the run goes on.
"""

import logging
from collections.abc import Sequence
from contextlib import closing
from zoneinfo import ZoneInfo

from lexinform.concurrency import fan_out
from lexinform.errors import RclCatalogRejectedError, ServiceUnavailableError, StateCheckpointError
from lexinform.models import (
    ActInfo,
    Bill,
    BillStatus,
    CheckAspect,
    ObservationMode,
    PublicationKind,
    PublicationStatus,
    RclProject,
    SourceOutcome,
    Stage,
    StatusChange,
    consultation_open,
    diff_stages,
    observe,
    process_summary,
    rcl_evidence,
    rcl_fingerprint,
    rcl_stages,
)
from lexinform.models.rcl import consultation_response_candidates
from lexinform.ports import BillRepository, Clock, EliGateway, SejmGateway
from lexinform.services.analysis import AnalysisService
from lexinform.services.analysis_applications import apply_analysis
from lexinform.services.posting import Poster
from lexinform.services.rcl_projects import RclProjectReader, regulation_act
from lexinform.services.sources import RclTextSource, print_of_project
from lexinform.services.tracking.consultations import ConsultationReminder
from lexinform.services.tracking.linking import Linker
from lexinform.services.tracking.stages import change_key, synthetic_key
from lexinform.services.tracking_result import TrackingResult

log = logging.getLogger(__name__)
MAX_BLOCKED_REFRESHES = 40
MAX_CONSECUTIVE_CATALOG_REJECTIONS = 3


class RclWatcher:
    def __init__(
        self,
        reader: RclProjectReader,
        repo: BillRepository,
        clock: Clock,
        poster: Poster,
        linker: Linker,
        gateway: SejmGateway,
        *,
        analysis: AnalysisService | None,
        eli: EliGateway | None = None,
        max_print_lookups: int = 3,
        consultations: ConsultationReminder | None,
        local_tz: ZoneInfo = ZoneInfo("Europe/Warsaw"),
        workers: int = 1,
    ) -> None:
        self._reader = reader
        self._repo = repo
        self._clock = clock
        self._poster = poster
        self._linker = linker
        self._gateway = gateway
        self._analysis = analysis
        self._eli = eli
        self._max_print_lookups = max_print_lookups
        self._consultations = consultations
        self._local_tz = local_tz
        self._texts = RclTextSource()
        self._workers = workers

    def check(
        self,
        bills: list[Bill],
        result: TrackingResult,
        *,
        publish: bool,
        quiet: Sequence[Bill] = (),
    ) -> bool:
        """Refresh the followed RCL projects among `bills` and post what changed; link the ones
        whose druk appeared. False when Telegram is down (RCL being down is only reported).

        `quiet` are projects with no card: refreshed and stored the same way, never delivered.
        """
        silent = {(b.term, b.number) for b in quiet}
        self._retry_changed_documents(result)
        followed = [b for b in (*bills, *quiet) if b.rcl is not None]
        try:
            followed = self._find_prints(followed)
        except ServiceUnavailableError as exc:
            result.partial_errors.append(f"Sejm: {exc.describe()}")
        if not self._link_pending(result, publish=publish):
            return False
        followed = [
            bill
            for bill in followed
            if (current := self._repo.get(bill.term, bill.number)) is not None
            and current.status is not BillStatus.LINKED
        ]
        projects: list[int] = []
        for bill in followed:
            assert bill.rcl is not None, "check() reserves only rows carrying actual RCL projects"
            projects.append(bill.rcl.id)
        omission_slots = self._reader.source_omission_inputs(tuple(projects))
        inputs = tuple(zip(followed, omission_slots, strict=True))
        catalog_rejections = 0
        with closing(
            fan_out(
                inputs,
                lambda item: self._reader.run_source_omission_input(
                    item[1], self._refresh, item[0]
                ),
                workers=self._workers,
            )
        ) as outcomes:
            for outcome in outcomes:
                bill = outcome.item[0]
                deliver = (bill.term, bill.number) not in silent
                if deliver:
                    result.checked += 1
                else:
                    result.observed += 1
                try:
                    project = outcome.result()
                    catalog_rejections = 0
                    act = self._read_act(bill, project, result)
                    results_due = self._results_due(bill, project)
                    change = self._detect(bill, project, result, deliver=deliver, act=act)
                except ServiceUnavailableError as exc:
                    self._checked(bill, ok=False, outage=True)
                    result.partial_errors.append(f"RCL: {exc.describe()}")
                    if isinstance(exc, RclCatalogRejectedError):
                        catalog_rejections += 1
                        if catalog_rejections < MAX_CONSECUTIVE_CATALOG_REJECTIONS:
                            log.warning("RCL catalog for %s unavailable: %s", bill.number, exc)
                            continue
                    log.error("RCL tracking stopped: %s", exc.describe())
                    break
                except Exception as exc:
                    self._checked(bill, ok=False)
                    result.failed += 1
                    log.exception("tracking %s failed: %s", bill.number, exc)
                    continue
                self._checked(bill, ok=True)
                if not deliver:
                    if change is not None:
                        result.changed += 1
                    continue
                fresh = self._repo.get(bill.term, bill.number) or bill
                try:
                    if (
                        publish
                        and act is not None
                        and not self._poster.posted(fresh, PublicationKind.ACT_PUBLISHED)
                    ):
                        result.count_post(self._poster.act_published(fresh), "acts_published")
                    if change is not None:
                        result.changed += 1
                        self._poster.tell(fresh, change, result, publish=publish)
                    if results_due and self._consultations is not None:
                        self._consultations.results_published(
                            fresh.model_copy(update={"rcl": project}), result, publish=publish
                        )
                except ServiceUnavailableError as exc:
                    result.abort(exc, failed=True)
                    return False
        return True

    def _retry_changed_documents(self, result: TrackingResult) -> None:
        """Reopen blocked prefilters after RCL advertises a later source modification."""
        pending = [
            bill
            for bill in self._repo.list_by_status(
                [BillStatus.DOCUMENT_AMBIGUOUS, BillStatus.DOCUMENT_UNSUPPORTED], limit=-1
            )
            if bill.rcl is not None
            and bill.rcl.modified is not None
            and bill.analysis is None
            and bill.summary.change_date.date() > bill.rcl.modified
            and (observations := self._repo.list_source_observations(bill.term, bill.number))
            and observations[-1].purpose == "prefilter"
        ][:MAX_BLOCKED_REFRESHES]
        projects = tuple(bill.rcl.id for bill in pending if bill.rcl is not None)
        omissions = self._reader.source_omission_inputs(projects)
        with closing(
            fan_out(
                tuple(zip(pending, omissions, strict=True)),
                lambda item: self._reader.run_source_omission_input(
                    item[1], self._refresh, item[0]
                ),
                workers=self._workers,
            )
        ) as outcomes:
            for outcome in outcomes:
                bill = outcome.item[0]
                try:
                    project = outcome.result()
                except ServiceUnavailableError as exc:
                    result.partial_errors.append(f"RCL document retry: {exc.describe()}")
                    break
                except Exception:
                    result.failed += 1
                    log.exception("blocked documents of %s could not be refreshed", bill.number)
                    continue
                if bill.rcl is not None and project.modified <= bill.rcl.modified:
                    continue
                with self._repo.atomic():
                    self._repo.save_rcl(bill.term, bill.number, project)
                    self._repo.set_status(
                        bill.term,
                        bill.number,
                        BillStatus.TEXT_PREFILTER_PENDING,
                        reason="text prefilter: retry after RCL source modification",
                    )

    def _find_prints(self, bills: list[Bill]) -> list[Bill]:
        """Ask the Sejm for the druk of a project that has been handed over and has none stored.

        Discovery stamps the print number on the run in which it first sees a druk whose
        `rclNum` names a followed project — once, and only then. A process without `rclNum`, or
        an outage in that one run, would leave the thread frozen at "направлен в Сейм" for good,
        so the hand-over is asked about again on every run, for a few projects at a time."""
        pending = [
            b for b in bills if b.rcl is not None and b.rcl.sent_to_sejm and not b.rcl.print_number
        ]
        known = {b.number: self._known_print(b) for b in pending}
        asked = [b for b in pending if known[b.number] is None][: self._max_print_lookups]
        found: dict[str, Bill] = {}
        for bill in [b for b in pending if known[b.number] is not None] + asked:
            assert bill.rcl is not None, "pending is filtered on the project above"
            number = known[bill.number] or print_of_project(self._gateway, bill.rcl, bill.term)
            if number is None:
                continue
            project = bill.rcl.model_copy(update={"print_number": number})
            self._repo.save_rcl(bill.term, bill.number, project)
            found[bill.number] = bill.model_copy(update={"rcl": project})
            log.info("%s went to the Sejm as druk %s", bill.number, number)
        return [found.get(b.number, b) for b in bills]

    def _known_print(self, bill: Bill) -> str | None:
        """The druk the database holds under this project's RM number (a detail named it)."""
        if bill.rcl is None or not bill.rcl.rm_number:
            return None
        druk = self._repo.find_print_by_rcl_num(bill.term, bill.rcl.rm_number)
        return druk.number if druk is not None else None

    def _link_pending(self, result: TrackingResult, *, publish: bool) -> bool:
        """Projects whose druk the Sejm discovery has seen: the print takes over the thread."""
        for bill in self._repo.list_rcl_awaiting_link():
            assert bill.rcl is not None and bill.rcl.print_number is not None, (
                "list_rcl_awaiting_link selects only projects with a print number"
            )
            try:
                self._linker.link(bill, bill.rcl.print_number, result, publish=publish)
            except StateCheckpointError:
                raise
            except ServiceUnavailableError as exc:
                result.abort(exc)
                return False
            except Exception as exc:
                result.failed += 1
                log.exception("linking %s to its druk failed: %s", bill.number, exc)
        return True

    def _checked(self, bill: Bill, *, ok: bool, outage: bool = False) -> None:
        self._repo.record_check(
            bill.term, bill.number, CheckAspect.PROCESS, at=self._clock.now(), ok=ok, outage=outage
        )

    def _refresh(self, bill: Bill) -> RclProject:
        """Network only: the project as RCL shows it now."""
        assert bill.rcl is not None, "check() refreshes only the bills that carry a project"
        if bill.rcl.is_regulation and bill.act is not None:
            return bill.rcl
        return self._reader.refresh(bill.rcl)

    def _read_act(self, bill: Bill, project: RclProject, result: TrackingResult) -> ActInfo | None:
        if not project.published_eli:
            return None
        if bill.act is not None and bill.act.eli == project.published_eli:
            if bill.act.entry_into_force is not None:
                return bill.act
            previous = bill.act
        else:
            previous = None
        try:
            act = regulation_act(self._eli, project)
        except ServiceUnavailableError as exc:
            result.partial_errors.append(f"ELI: {exc.describe()}")
            return previous
        return act or previous

    def _detect(
        self,
        bill: Bill,
        project: RclProject,
        result: TrackingResult,
        *,
        deliver: bool = True,
        act: ActInfo | None = None,
    ) -> StatusChange | None:
        """Source observations advance only with their delivery work after network preparation."""
        fresh = bill
        content_changed = False
        document = self._texts.locate(
            bill.model_copy(update={"rcl": project, "act": act or bill.act})
        ).document
        if bill.status is BillStatus.REANALYSIS_READY and bill.ready_analysis is not None:
            document = bill.ready_analysis.located.document or document
        paid = deliver or bill.observation_mode is not ObservationMode.METADATA
        if (
            paid
            and self._analysis is not None
            and bill.analysis is not None
            and document is not None
            and document.url != bill.analysis.source_url
        ):
            try:
                fresh, reanalysed = self._analysis.prepare_reanalysis(
                    bill, document, previous_document=self._texts.locate(bill).document
                )
            except ServiceUnavailableError as exc:
                if act is None:
                    raise
                result.partial_errors.append(f"Regulation text: {exc.describe()}")
                reanalysed = False
            if reanalysed and fresh.analysis is not None:
                result.count_reanalysis(fresh.analysis)
                content_changed = fresh.analysis.analysis.names_changes
        new_fp = rcl_fingerprint(project)
        stages = rcl_stages(project)
        with self._repo.atomic():
            if fresh.analysis is not None:
                apply_analysis(
                    self._repo, bill.term, bill.number, fresh.analysis, now=self._clock.now()
                )
            self._repo.save_rcl(bill.term, bill.number, project)
            self._repo.upsert_summary(
                process_summary(project, term=bill.term), now=self._clock.now()
            )
            self._repo.save_stages(bill.term, bill.number, stages, new_fp)
            if act is not None:
                self._repo.save_act(bill.term, bill.number, act)
            change = self._detect_change(bill, project, stages, new_fp, content_changed)
            fresh = self._repo.get(bill.term, bill.number) or bill
            if (
                deliver
                and act is not None
                and not self._poster.posted(fresh, PublicationKind.ACT_PUBLISHED)
            ):
                card = self._poster.card(fresh)
                original = (
                    Bill.model_validate_json(card.delivery.bill_json)
                    if card is not None and card.delivery is not None and card.delivery.bill_json
                    else None
                )
                if (
                    original is not None
                    and original.act is not None
                    and original.act.eli == act.eli
                ):
                    self._poster.record(
                        fresh, PublicationKind.ACT_PUBLISHED, PublicationStatus.SKIPPED
                    )
                else:
                    self._poster.prepare_message(fresh, PublicationKind.ACT_PUBLISHED)
            if change is not None and deliver:
                self._poster.prepare(fresh, change)
            if deliver and self._consultations is not None:
                if self._results_due(bill, project):
                    self._consultations.prepare_results(fresh)
                if self._new_consultation_response(bill, project):
                    self._consultations.review_documents(fresh, result)
            self._repo.save_observed_process(
                bill.term, bill.number, observe(fresh, closure_date=fresh.observed_closure_date)
            )
        return change

    @staticmethod
    def _new_consultation_response(bill: Bill, project: RclProject) -> bool:
        if bill.rcl is None:
            return False
        known = {document.id for document in consultation_response_candidates(bill.rcl)}
        return any(
            document.id not in known and document.readable
            for document in consultation_response_candidates(project)
        )

    def _detect_change(
        self,
        bill: Bill,
        project: RclProject,
        stages: tuple[Stage, ...],
        new_fp: str,
        content_changed: bool,
    ) -> StatusChange | None:
        now = self._clock.now()
        stored = bill.rcl
        assert stored is not None, "check() records changes only of bills that carry a project"
        closure = rcl_evidence(
            project
        ).source is SourceOutcome.WITHDRAWN and not self._repo.closure_announced(
            bill.term, bill.number
        )
        new_stages = diff_stages(bill.stages, stages)
        # Reading the letter late is not an event. A project taken by its text arrives with no
        # window at all (`RclDiscoveryService.read_consultations` fills it in), and a window
        # that shut in June is nothing a reader can act on: «Открылись публичные консультации»
        # over it invites them to a door that is closed.
        previous = stored.consultation.deadline if stored.consultation else None
        deadline = project.consultation.deadline if project.consultation else None
        consultation_opened = (
            not closure
            and (stored.consultation is None or (deadline is not None and previous != deadline))
            and project.consultation is not None
            and consultation_open(
                bill.model_copy(update={"rcl": project}),
                now.astimezone(self._local_tz).date(),
            )
        )
        if project.published_eli:
            new_stages = []
        if not (new_stages or content_changed or closure or consultation_opened):
            return None
        fresh = self._repo.get(bill.term, bill.number) or bill
        change = self._poster.record_change(
            StatusChange(
                term=bill.term,
                number=bill.number,
                old_fingerprint=bill.stages_fingerprint,
                new_fingerprint=change_key(
                    synthetic_key(f"consultation/{deadline}", new_fp)
                    if consultation_opened
                    else new_fp,
                    fresh,
                    closed=closure,
                ),
                previous_deadline=previous if consultation_opened else None,
                new_stages=new_stages,
                closure_detected=closure,
                passed=False if closure else None,
                content_changed=content_changed,
                consultation_opened=consultation_opened,
                detected_at=now,
            )
        )
        if change is None:
            return None
        log.info(
            "%s: %s%s%s",
            bill.number,
            "; ".join(st.stage_name for st in new_stages) or "no new stage",
            " + new text" if content_changed else "",
            " + consultation opened" if consultation_opened else "",
        )
        return change

    def _results_due(self, bill: Bill, project: RclProject) -> bool:
        """The "opinions published" notice is due: opinions (stanowiska) or the ministry's answer
        appeared since the stored copy, or they were seen before and the notice failed to post
        (the stored copy is refreshed before the post, so the failed row is the only trace)."""
        now = project.consultation
        if now is None or not now.results_published:
            return False
        before = bill.rcl.consultation if bill.rcl else None
        if before is None:
            # The first sight of a window is not news about it: a project taken by its text
            # arrives with none at all, and the stanowiska such a project already carries were
            # published while nobody here was watching. What appears under our eyes is told.
            return False
        if not before.results_published:
            return True
        return self._poster.retry_due(bill, PublicationKind.CONSULTATION_RESULTS)
