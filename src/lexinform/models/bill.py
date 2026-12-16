"""The aggregate the services work on: a bill with its status, stages, analysis, submission,
act and authors, plus the two bookkeeping rows (publications and detected status changes).

What the stage tree says about where the bill *stands* lives here too, because `Bill` itself asks
it (`process_stages`, `veto_stood`, `end_names_veto_sustained`). What it says about where the bill
is *going* is `models/phases.py`, which reads this module and is read by nothing in it.
"""

import datetime as dt
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from lexinform.models.analysis import (
    AmendmentsRecord,
    AnalysisRecord,
    JointRecord,
    SupplementRecord,
)
from lexinform.models.attention import AttentionAssessment
from lexinform.models.editorial import Editorial
from lexinform.models.enums import BillStatus, PublicationKind, PublicationStatus, VetoOutcome
from lexinform.models.evidence import (
    end_names_veto_sustained as end_names_veto_sustained,
)
from lexinform.models.evidence import (
    veto_decision as veto_decision,
)
from lexinform.models.evidence import (
    veto_evidence,
)
from lexinform.models.observations import DeliveryPlan, ObservedProcess
from lexinform.models.participation import ConsultationWindow as ConsultationWindow
from lexinform.models.participation import ParticipationSnapshot
from lexinform.models.rcl import RclProject
from lexinform.models.reviews import DocumentReviewRecord, ReviewSource, ReviewWork
from lexinform.models.sejm import (
    ActInfo,
    AgendaItem,
    BillAuthors,
    BillSubmission,
    ProcessSummary,
    SejmSourceOrigin,
    Stage,
    TextDocument,
)
from lexinform.models.senate import SenateAct
from lexinform.models.source_checks import ObservationBasis, ObservationMode
from lexinform.models.wykaz import WykazEntry


class LocatedText(BaseModel):
    model_config = ConfigDict(frozen=True)
    summary: ProcessSummary | None = None
    stages: tuple[Stage, ...] | None = None
    document: TextDocument | None = None
    sejm_origin: SejmSourceOrigin | None = Field(default=None, exclude=True)


class ReadyAnalysis(BaseModel):
    record: AnalysisRecord
    located: LocatedText
    text: str = ""


class Bill(BaseModel):
    """One row of the `bills` table: everything we know and decided about a bill.

    A row keeps the numbers of its other lives: `linked_number` is the print an RPW entry or an
    RCL project became and the other way round, `linked_wykaz_number` the wykaz number a print
    carries on so the card keeps its tag. `discontinued_at` is stamped when a term ended with the
    bill unfinished (zasada dyskontynuacji): nothing more can happen to it under this number.
    """

    summary: ProcessSummary
    status: BillStatus
    prefilter_hits: list[str] = Field(default_factory=list)
    stages: tuple[Stage, ...] = ()
    stages_fingerprint: str | None = None
    observed_closure_date: dt.date | None = None
    consultation_review: DocumentReviewRecord | None = None
    commission_review: DocumentReviewRecord | None = None
    act_application_review: DocumentReviewRecord | None = None
    review_work: tuple[ReviewWork, ...] = ()
    committee_documents: tuple[ReviewSource, ...] | None = None
    observed_process: ObservedProcess | None = None
    analysis: AnalysisRecord | None = None
    editorial: Editorial = Field(default_factory=Editorial)
    analysis_attempts: int = 0
    analysis_generation: int = 0
    awaiting_batch_since: dt.datetime | None = None
    ready_analysis: ReadyAnalysis | None = None
    last_error: str | None = None
    submission: BillSubmission | None = None
    linked_number: str | None = None
    linked_wykaz_number: str | None = None
    act: ActInfo | None = None
    authors: BillAuthors | None = None
    agenda: tuple[AgendaItem, ...] = ()
    rcl: RclProject | None = None
    wykaz: WykazEntry | None = None
    senate: SenateAct | None = None
    seen_supplements: tuple[str, ...] | None = None
    """The documents filed to the print that the channel already knows about. None means they
    were never recorded: the next run takes what the print has now as the starting point and
    tells none of it, the way a first sight of the stages seeds the fingerprint silently."""
    joint: JointRecord | None = None
    """How this print differs from the others considered jointly with it, when the channel
    answers for it under their card rather than giving it one of its own."""
    discontinued_at: dt.datetime | None = None
    observation_mode: ObservationMode | None = None
    """None is a row from before observation modes: unknown, not off."""
    observation_basis: ObservationBasis | None = None
    first_seen_at: dt.datetime
    last_checked_at: dt.datetime

    @property
    def term(self) -> int:
        return self.summary.term

    @property
    def number(self) -> str:
        return self.summary.number

    @property
    def reader_name(self) -> str:
        return self.editorial.mnemonic.name if self.editorial.mnemonic else self.summary.title

    @property
    def is_pre_print(self) -> bool:
        return self.summary.is_pre_print

    @property
    def is_rcl(self) -> bool:
        return self.summary.is_rcl

    @property
    def is_wykaz(self) -> bool:
        return self.summary.is_wykaz

    @property
    def has_process(self) -> bool:
        return self.summary.has_process

    @property
    def has_thread(self) -> bool:
        """Whether the bill's card is in the channel and its news go under it."""
        return self.observation_basis is ObservationBasis.TELEGRAM_THREAD

    @property
    def last_stage(self) -> Stage | None:
        """Where the bill stands; `process_stages` names the nodes that do not answer that.

        The *top-level* stage, never a child of it: what the Sejm did is the parent, its children
        the paperwork that followed. The newest node of a flattened tree is one of those, so druk
        2842's card said «направлен в комиссию ENM» over a bill whose news was a veto.
        """
        top = process_stages(self.stages)
        return top[-1] if top else None

    @property
    def last_stage_detail(self) -> Stage | None:
        """The newest child of `last_stage`, when it adds something the parent does not say:
        which committee the bill went to, how the Sejm voted.

        A referral to `Sejm` names no committee — it is the API's way of saying the reading is a
        plenary one, which "направлен на I чтение" and "what comes next" both say already.
        """
        last = self.last_stage
        if last is None or not last.children:
            return None
        detail = last.children[-1]
        if detail.stage_type == "Referral" and detail.committee_code == PLENARY_COMMITTEE_CODE:
            return None
        return detail

    @property
    def consultation(self) -> ConsultationWindow | None:
        """The public consultation, if the bill has (or had) one."""
        if self.rcl is not None:
            rcl = self.rcl.consultation
            if rcl is None:
                return None
            return ConsultationWindow(
                source="rcl",
                start=rcl.letter_date,
                end=rcl.deadline,
                email=rcl.email,
                letter_url=rcl.letter_url,
                results_published=rcl.results_published,
                days=rcl.days,
            )
        sub = self.submission
        if sub is None or not sub.public_consultation or sub.consultation_end is None:
            return None
        return ConsultationWindow(
            source="sejm",
            start=sub.consultation_start,
            end=sub.consultation_end,
            form_url=sub.consultation_url,
            survey_url=sub.survey_url,
            results_published=sub.consultation_results,
        )


class ParticipationBill(Bill):
    model_config = ConfigDict(frozen=True)

    participation: ParticipationSnapshot

    @property
    def consultation(self) -> ConsultationWindow | None:
        return self.participation.consultation


def participation_view(bill: Bill, participation: ParticipationSnapshot | None) -> Bill:
    if participation is None:
        return bill
    return ParticipationBill.model_validate(bill.model_dump() | {"participation": participation})


ASIDE_STAGE_TYPES = frozenset({"GovermentPosition", "Opinion"})
PLENARY_COMMITTEE_CODE = "Sejm"
"""The `committeeCode` the API puts on a referral to a reading at a sitting of the whole
Sejm: not a committee, and nothing a reader can write to."""


def veto_stood(stages: tuple[Stage, ...]) -> bool:
    """The Sejm voted on the President's veto and did not reach the 3/5 majority.

    The Sejm's vote settles it, not the `End` node: of the fifteen processes of terms 8-10 whose
    `PresidentMotionConsideration` decided "nie uchwalona ponownie", eight keep `End` =
    "Uchwalono" and `passed` = true, exactly as if the law had survived.
    """
    return veto_outcome(stages) is VetoOutcome.SUSTAINED


def veto_outcome(stages: tuple[Stage, ...]) -> VetoOutcome | None:
    return veto_evidence(stages).veto


def process_stages(stages: tuple[Stage, ...]) -> list[Stage]:
    """The top-level stages that say where the bill stands.

    Two kinds of node are dropped. `ASIDE_STAGE_TYPES` arrive beside the process without moving
    it and land last in the tree while the bill sits in committee. And `End` ("Uchwalono") is
    appended at the third reading and kept last while the Senate, the President and Dziennik
    Ustaw are all still ahead, so taking it for the current step marks the reader's last two
    windows as passed. The `End` of a bill a veto killed says something of its own and stays,
    decided by the node's own wording and not by `veto_stood`.
    """
    top = [st for st in stages if st.stage_type not in ASIDE_STAGE_TYPES]
    if top and top[-1].stage_type == "End" and not end_names_veto_sustained(top[-1]):
        top.pop()
    return top


class Publication(BaseModel):
    """One Telegram post (or the decision not to send one), written before sending."""

    id: int | None = None
    delivery: DeliveryPlan | None = None
    attention: AttentionAssessment | None = None
    term: int
    number: str
    attempts: int = 0
    kind: PublicationKind
    status: PublicationStatus
    channel_id: str
    ref: str | None = None
    """Distinguishes posts of one kind that recur per bill (agenda: the sitting)."""
    message_id: int | None = None
    telegram_chat_id: int | None = Field(
        default=None, ge=-(2**52 - 1), lt=0, strict=True, exclude_if=lambda value: value is None
    )
    document_message_ids: list[int] = Field(default_factory=list)
    status_change_id: int | None = None
    created_at: dt.datetime
    sent_at: dt.datetime | None = None
    error: str | None = None
    rendered_sha256: str | None = None
    """Digest of the card text as last sent (`new_bill`)."""

    @model_validator(mode="after")
    def original_telegram_receipt(self) -> Self:
        if self.telegram_chat_id is not None and (
            self.kind is not PublicationKind.STATUS_UPDATE
            or self.status is not PublicationStatus.SENT
            or self.message_id is None
            or self.message_id <= 0
            or self.sent_at is None
            or self.sent_at.utcoffset() is None
        ):
            raise ValueError("A numeric Telegram channel requires an original sent status update")
        return self


class SittingNews(BaseModel):
    """One line of the sittings roundup: a sitting announced, moved or taken back for a bill."""

    model_config = ConfigDict(frozen=True)

    bill: Bill
    item: AgendaItem
    moved_from: AgendaItem | None = None
    cancelled: bool = False
    still_meets: bool = False
    card_message_id: int | None = None

    @classmethod
    def of(cls, kind: PublicationKind, plan: DeliveryPlan) -> SittingNews:
        """The line as the publication's frozen plan describes it, never newer facts."""
        assert plan.item_json is not None, "an agenda publication is prepared with its item"
        moved = plan.moved_from_json
        return cls(
            bill=participation_view(Bill.model_validate_json(plan.bill_json), plan.participation),
            item=AgendaItem.model_validate_json(plan.item_json),
            moved_from=AgendaItem.model_validate_json(moved) if moved else None,
            cancelled=kind is PublicationKind.AGENDA_CANCELLED,
            still_meets=plan.still_meets,
            card_message_id=plan.reply_to,
        )


class StatusChange(BaseModel):
    """A detected change worth one update post; unique per (bill, new_fingerprint)."""

    id: int | None = None
    term: int
    number: str
    old_fingerprint: str | None
    new_fingerprint: str
    new_stages: list[Stage]
    closure_detected: bool = False
    decision_changed: bool = False
    passed: bool | None = None
    content_changed: bool = False
    withdrawn: bool = False
    """A pre-print bill withdrawn before getting a print number."""
    discontinued: bool = False
    """The term ended before the Sejm finished with the bill."""
    consultation_opened: bool = False
    previous_deadline: dt.date | None = Field(default=None, exclude_if=lambda value: value is None)
    amendments: AmendmentsRecord | None = None
    """What the amendments announced by this change do (Senate resolution, "-A" report), when
    their document could be read and summarised."""
    supplements: list[SupplementRecord] = Field(default_factory=list)
    """The documents filed to the print since the last check, digested: the government's
    position, the OSR, an opinion that raised something."""
    detected_at: dt.datetime


class UpdateNews(BaseModel):
    model_config = ConfigDict(frozen=True)

    bill: Bill
    change: StatusChange
    card_message_id: int | None = None
