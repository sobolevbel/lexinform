"""Finds new and changed government projects on RCL and prefilters the new ones.

The list page sorted by modification date is read once per run. A new project costs one page:
the keyword prefilter runs on title, hasła and działy of the timeline page; only a candidate gets
its catalogs and consultation letter read, a title miss gets the one catalog with the newest text
for the text prefilter. Known projects only get their `change_date` refreshed, so that tracking
looks at them.
"""

import datetime as dt
import functools
import logging
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field

from lexinform.concurrency import fan_out
from lexinform.errors import ServiceUnavailableError, UnsupportedRclProjectError
from lexinform.keywords import KeywordPrefilter, accept_title_hits
from lexinform.models import (
    ActInfo,
    BillStatus,
    RclProject,
    RclProjectSummary,
    normalize_wykaz_number,
    process_summary,
    rcl_fingerprint,
    rcl_num_key,
    rcl_number,
    rcl_stages,
    wykaz_number,
)
from lexinform.models.rcl import is_regulation_title, unsupported_project_kind
from lexinform.models.sejm import POLAND_TZ
from lexinform.ports import BillRepository, Clock, EliGateway, RclGateway, SejmGateway
from lexinform.services.predecessors import NOT_FOLLOWED
from lexinform.services.rcl_projects import RclProjectReader, regulation_act
from lexinform.services.sources import print_of_project
from lexinform.services.terms import TermResolver

log = logging.getLogger(__name__)

CONSULTATION_READ_ATTEMPTS = 2

# A page's worth of network reads, not an LLM budget: kept apart from `opts.max_analyze` so this
# phase's own batch size never depends on the analysis cost cap.
CONSULTATION_READ_BATCH = 40


@dataclass
class RclDiscoveryResult:
    """Counters of one RCL discovery phase."""

    seen: int = 0
    new: int = 0
    refreshed: int = 0
    prefilter_hits: int = 0
    rejected: list[str] = field(default_factory=list)
    planned: int = 0
    over: int = 0
    failed: int = 0


class RclDiscoveryService:
    def __init__(
        self,
        rcl: RclGateway,
        repo: BillRepository,
        reader: RclProjectReader,
        prefilter: KeywordPrefilter,
        clock: Clock,
        *,
        text_prefilter: bool = True,
        workers: int = 1,
        terms: TermResolver | None = None,
        eli: EliGateway | None = None,
        sejm: SejmGateway | None = None,
    ) -> None:
        self._rcl = rcl
        self._eli = eli
        self._sejm = sejm
        self._terms = terms
        self._repo = repo
        self._reader = reader
        self._prefilter = prefilter
        self._clock = clock
        self._text_prefilter = text_prefilter
        self._workers = workers

    def discover(
        self, term: int, since: dt.datetime, *, from_register: Sequence[int] = ()
    ) -> RclDiscoveryResult:
        """Projects modified since `since`, plus the ones the register named; an RCL outage
        propagates (the phase is over).

        A project is looked up without a term, RCL ids not being bound to one. One that continues
        a followed plan is left to the tracking phase, where the wykaz row hands its thread over.

        `from_register` is the wykaz phase's find and the only way in for a project the listing
        does not show as changed: the walk is by modification date, so a project untouched since
        this bot's first run is invisible to it (twelve were live on 15 Sept 2026).
        """
        result = RclDiscoveryResult()
        started = self._terms.started(term) if self._terms is not None else None
        new_rows: list[RclProjectSummary] = []
        for row in self._rcl.list_projects(modified_since=since.date()):
            result.seen += 1
            kind = unsupported_project_kind(row.title)
            if kind is not None:
                result.rejected.append(f"{term}/{rcl_number(row.id)}")
                log.info("%s", UnsupportedRclProjectError(rcl_number(row.id), kind))
                continue
            self._remember_number(row)
            existing = self._repo.find_rcl(rcl_number(row.id))
            if existing is None:
                if self._continues_a_plan(row, result):
                    continue
                new_rows.append(row)
                continue
            if row.modified is None:
                continue
            modified = dt.datetime.combine(row.modified, dt.time(0, 0), tzinfo=dt.UTC)
            if modified > existing.summary.change_date:
                refreshed = existing.summary.model_copy(update={"change_date": modified})
                self._repo.upsert_summary(refreshed, now=self._clock.now())
                result.refreshed += 1
        known = self._repo.prints_by_rcl_num(term)
        read = functools.partial(self._read, term=term, started=started, known=known)
        omission_slots = self._reader.source_omission_inputs(tuple(row.id for row in new_rows))
        inputs = tuple(zip(new_rows, omission_slots, strict=True))
        with closing(
            fan_out(
                inputs,
                lambda item: self._reader.run_source_omission_input(item[1], read, item[0]),
                workers=self._workers,
            )
        ) as outcomes:
            for outcome in outcomes:
                try:
                    project = outcome.result()
                except UnsupportedRclProjectError as exc:
                    result.rejected.append(f"{term}/{exc.number}")
                    log.info("%s", exc)
                    continue
                except ServiceUnavailableError:
                    raise
                except Exception as exc:
                    result.failed += 1
                    log.warning("RCL project %s not read: %s", outcome.item[0].id, exc)
                    continue
                self._ingest(term, project, result, started=started)
        for project_id in from_register:
            self._take(term, project_id, result, started=started)
        log.info(
            "RCL discovery: seen=%d new=%d refreshed=%d prefilter_hits=%d over=%d failed=%d",
            result.seen,
            result.new,
            result.refreshed,
            result.prefilter_hits,
            result.over,
            result.failed,
        )
        return result

    def _take(
        self, term: int, project_id: int, result: RclDiscoveryResult, *, started: dt.date | None
    ) -> None:
        """One project by its id, read and judged exactly as the walk of the listing would.

        A project already stored is left alone: the watcher, not discovery, refreshes it. A
        single project that cannot be read is a warning and not the end of the phase, as in the
        walk itself — only an outage propagates.
        """
        if self._repo.find_rcl(rcl_number(project_id)) is not None:
            return
        result.seen += 1
        known = self._repo.prints_by_rcl_num(term)
        try:
            project = self._deepen(
                self._reader.timeline(project_id), term=term, started=started, known=known
            )
        except UnsupportedRclProjectError as exc:
            result.rejected.append(f"{term}/{exc.number}")
            log.info("%s", exc)
            return
        except ServiceUnavailableError:
            raise
        except Exception as exc:
            result.failed += 1
            log.warning("RCL project %s named by the register not read: %s", project_id, exc)
            return
        log.info("RCL %s: named by the register, not seen by the listing", project_id)
        self._ingest(term, project, result, started=started)

    def read_consultations(self, *, limit: int = CONSULTATION_READ_BATCH) -> int:
        """Read a missing consultation letter before a card can lose its action window.

        A project taken by its text is read for that text alone (`_deepen` → `with_text`), so the
        letter sits in a catalog nobody opened and nothing opens later — the watcher only refreshes
        a project the listing shows as changed. Without it the card goes out with no deadline, no
        address and no reminder, and `action_rcl_window_closed` cannot be reached at all.

        A project can have moved to `analyzed` after a transient failure, so that status belongs
        in the retry queue too. Two failed reads are recorded on the project: this repairs old
        rows without making a project that genuinely has no letter cost a request forever.
        `list_rcl_missing_consultation`, not `list_by_status`: a candidate pool ordered by
        recency could strand a stale row outside `limit` for good as newer bills piled up.
        """
        read = 0
        for bill in self._repo.list_rcl_missing_consultation(limit=limit):
            project = bill.rcl
            if project is None:  # the query's own guarantee, kept for mypy's narrowing
                continue
            if project.consultation_attempts >= CONSULTATION_READ_ATTEMPTS:
                continue
            if project.consultation_stage is None:
                continue
            try:
                complete = self._reader.with_consultation(project)
            except ServiceUnavailableError:
                raise
            except Exception as exc:
                log.warning("consultation of %s not read: %s", bill.number, exc)
                self._repo.save_rcl(
                    bill.term,
                    bill.number,
                    project.model_copy(
                        update={"consultation_attempts": project.consultation_attempts + 1}
                    ),
                )
                continue
            complete = complete.model_copy(
                update={
                    "consultation_attempts": (
                        CONSULTATION_READ_ATTEMPTS
                        if complete.consultation is None
                        else project.consultation_attempts + 1
                    )
                }
            )
            self._repo.save_rcl(bill.term, bill.number, complete)
            read += 1
            log.info("%s: consultation %s", bill.number, complete.consultation)
        return read

    def index_numbers(self, since: dt.date) -> int:
        """Walk the listing and only write down which project carries which wykaz number.

        The listing is the one place that join is published, and reading it costs nothing beyond
        the pages themselves — no timeline, no catalog. A run does this as it goes; this is the
        way to fill in the years before the bot, which is what tells a plan still worth a card
        from one whose project has been on RCL since 2025.
        """
        seen = 0
        for row in self._rcl.list_projects(modified_since=since):
            seen += 1
            self._remember_number(row)
        log.info("RCL numbers indexed: %d row(s) since %s", seen, since)
        return seen

    def _remember_number(self, row: RclProjectSummary) -> None:
        if is_regulation_title(row.title) or unsupported_project_kind(row.title) is not None:
            return
        number = normalize_wykaz_number(row.wykaz_number)
        if number is not None:
            self._repo.remember_rcl_wykaz_number(number, row.id, row.created)

    def _continues_a_plan(self, row: RclProjectSummary, result: RclDiscoveryResult) -> bool:
        """A project published under the number of a plan we follow: stamp it on the plan and
        leave the row alone. Ingesting it here would give the same bill a second card before
        the linker could hand the plan's card over (`publishing._inherited_card` keys on the
        link, which does not exist yet)."""
        if is_regulation_title(row.title):
            return False
        number = normalize_wykaz_number(row.wykaz_number)
        if number is None:
            return False
        plan = self._repo.find_wykaz(wykaz_number(number))
        if plan is None or plan.wykaz is None or plan.status in NOT_FOLLOWED:
            return False
        if plan.wykaz.rcl_project_id != row.id:
            self._repo.save_wykaz(
                plan.term, plan.number, plan.wykaz.model_copy(update={"rcl_project_id": row.id})
            )
            log.info("RCL %s is the project of the planned bill %s", row.id, plan.number)
        result.planned += 1
        return True

    def _read(
        self,
        row: RclProjectSummary,
        *,
        term: int,
        started: dt.date | None,
        known: Mapping[str, str],
    ) -> RclProject:
        """Network only: as much of the project as its prefilter verdict needs.

        A project that is already over is read no further: `_ingest` records the skip.
        """
        project = self._reader.timeline(row.id)
        return self._deepen(project, term=term, started=started, known=known)

    def _deepen(
        self,
        project: RclProject,
        *,
        term: int,
        started: dt.date | None,
        known: Mapping[str, str],
    ) -> RclProject:
        """How much of a project is read is what its title's verdict decides; a project whose
        druk is stored (`known`, by RM number) is read no further and carries that druk."""
        if (
            project.published_eli
            or project.is_over
            or self._closed_regulation(project)
            or project.history_on_arrival(term=term, term_started=started)
        ):
            return project
        druk = (
            known.get(rcl_num_key(project.rm_number))
            if project.rm_number and not project.is_regulation
            else None
        )
        if druk is None and self._sejm is not None and project.sent_to_sejm:
            druk = print_of_project(self._sejm, project, term)
        if druk is not None:
            return project.model_copy(update={"print_number": druk})
        if accept_title_hits(self._hits(project, term=0)):
            log.info(
                "RCL %s (%s): candidate, reading its catalogs", project.id, project.wykaz_number
            )
            return self._reader.complete(project)
        if self._text_prefilter:
            log.info(
                "RCL %s (%s): title miss, reading its newest text", project.id, project.wykaz_number
            )
            return self._reader.with_text(project)
        return project

    @staticmethod
    def _closed_regulation(project: RclProject) -> bool:
        return (
            project.is_regulation
            and not project.is_open
            and not (project.awaiting_publication or project.published_eli)
        )

    def _already_in_force(self, act: ActInfo | None) -> bool:
        return (
            act is not None
            and act.entry_into_force is not None
            and act.entry_into_force <= self._clock.now().astimezone(POLAND_TZ).date()
        )

    def _hits(self, project: RclProject, *, term: int) -> list[str]:
        summary = process_summary(project, term=term)
        return self._prefilter.match(summary.title, summary.description)

    def _ingest(
        self,
        term: int,
        project: RclProject,
        result: RclDiscoveryResult,
        *,
        started: dt.date | None,
    ) -> None:
        """Store the project and decide what happens to it.

        One closed on RCL without ever reaching the Sejm, before we saw it, is history: a card
        would invite action on something nobody is working on.
        """
        try:
            act = regulation_act(self._eli, project)
        except ServiceUnavailableError as exc:
            result.failed += 1
            log.warning("%s: %s", project.number, exc.describe())
            return
        if project.published_eli and act is None:
            result.failed += 1
            log.warning(
                "%s: regulation %s not confirmed in ELI", project.number, project.published_eli
            )
            return
        summary = process_summary(project, term=term)
        bill = self._repo.upsert_summary(summary, now=self._clock.now())
        self._repo.save_rcl(term, bill.number, project)
        self._repo.save_stages(term, bill.number, rcl_stages(project), rcl_fingerprint(project))
        if act is not None:
            self._repo.save_act(term, bill.number, act)
        if project.is_over or self._closed_regulation(project) or self._already_in_force(act):
            self._repo.set_status(
                term,
                bill.number,
                BillStatus.SKIPPED_CLOSED,
                reason=(
                    f"already in force ({act.display_address})"
                    if act is not None
                    else f"closed on RCL on {project.modified}, before it was first seen"
                ),
            )
            log.info(
                "%s was closed on RCL on %s before we saw it: not followed",
                bill.number,
                project.modified,
            )
            result.over += 1
            result.new += 1
            return
        if project.history_on_arrival(term=term, term_started=started):
            self._repo.set_status(
                term,
                bill.number,
                BillStatus.SKIPPED_CLOSED,
                reason=f"term {project.term_label} project, still on RCL since {project.modified}",
            )
            log.info("%s is a past term's project, still since %s", bill.number, project.modified)
            result.over += 1
            result.new += 1
            return
        if project.print_number is not None and not project.is_regulation:
            # The druk is the bill with the text: the RCL watcher links the project to it.
            self._repo.set_status(
                term,
                bill.number,
                BillStatus.SKIPPED_PREFILTER,
                reason=f"is druk {project.print_number} already: not read on RCL",
            )
            log.info("%s is druk %s already: left to the linker", bill.number, project.print_number)
            result.new += 1
            return
        hits = self._hits(project, term=term)
        if accept_title_hits(hits):
            status = BillStatus.ANALYSIS_PENDING
            result.prefilter_hits += 1
            log.info("candidate %s (%s): %s", bill.number, ", ".join(hits), summary.title)
        elif self._text_prefilter and (project.text_documents() or act is not None):
            status = BillStatus.TEXT_PREFILTER_PENDING
        else:
            status = BillStatus.SKIPPED_PREFILTER
            result.rejected.append(f"{term}/{bill.number}")
        self._repo.set_status(term, bill.number, status, prefilter_hits=hits)
        result.new += 1
