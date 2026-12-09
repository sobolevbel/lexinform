"""Where the text of a bill comes from, per source system.

`TextSources` picks the source for a bill; the analysis and the text prefilter only know the
`TextSource` port. Sejm prints come with a legislative process (fresh metadata and stages); an
RPW entry has no process at all, only its file on orka.sejm.gov.pl, and a register entry has no
text anywhere yet, so it is the one source the model still reads as metadata alone.
"""

import hashlib
import logging
import re
from datetime import UTC, datetime
from urllib.parse import urlparse

from lexinform.commission_reviews import commission_sources, parliamentary_commission_sources
from lexinform.document_versions import normative_name
from lexinform.errors import ServiceUnavailableError
from lexinform.models import (
    FULL_TEXT_SOURCES,
    ORKA_BASE_URL,
    AnalysisRecord,
    Bill,
    DecisionState,
    DocumentType,
    LocatedText,
    PrintInfo,
    ProcessDetail,
    RclDocument,
    RclProject,
    ReadingOutcome,
    ReviewPurpose,
    ReviewSource,
    Stage,
    TextDocument,
    flatten_stages,
    latest_text_document,
    reading_evidence,
    submission_pdf_url,
    third_reading_kept_the_text,
)
from lexinform.models.rcl import (
    consultation_response_candidates,
    regulation_annex_name,
    text_rank,
    text_role,
)
from lexinform.models.sejm import (
    SejmAdoptionOrigin,
    SejmCommitteeDraftOrigin,
    SejmProposalOrigin,
    SejmRepresentationOrigin,
    print_part_number,
    sejm_adopted_text_url,
)
from lexinform.ports import ConsultationDocuments, SejmGateway, TextSource


def _rcl_link_conflict(project: RclProject, document: RclDocument) -> bool:
    url = urlparse(document.url)
    match = re.match(r"/docs/+\d+/(\d+)/", url.path)
    return (
        url.hostname == "legislacja.rcl.gov.pl"
        and match is not None
        and int(match[1]) != project.id
    )


log = logging.getLogger(__name__)


def fetch_print(gateway: SejmGateway, bill: Bill) -> PrintInfo | None:
    """The print, or None when the API has none for this number (a warning, not a failure)."""
    try:
        info = gateway.get_print(bill.term, bill.number)
    except ServiceUnavailableError:
        raise
    except Exception as exc:
        log.warning("print %s unavailable: %s", bill.number, exc)
        return None
    amendments = gateway.self_amendments(bill.term, bill.number)
    related = {extra.number: extra for extra in (*info.additional_prints, *amendments)}
    return info.model_copy(update={"additional_prints": tuple(related.values())})


def print_of_project(gateway: SejmGateway, project: RclProject, term: int) -> str | None:
    """The print number of a project that already went to the Sejm; None while it has not.
    The RM number the hand-over stage carries names the process (`ProcessSummary.rcl_num`)."""
    if project.is_regulation:
        return None
    if project.print_number:
        return project.print_number
    if not project.rm_number:
        return None
    try:
        handover = next(
            (st.modified for st in reversed(project.stages) if st.is_sejm and st.reached), None
        )
        found = gateway.find_process_by_rcl_num(term, project.rm_number, since=handover)
    except ServiceUnavailableError:
        raise
    except Exception as exc:
        log.warning("looking up the print of %s failed: %s", project.rm_number, exc)
        return None
    return found.number if found is not None else None


def original_document(print_info: PrintInfo | None) -> TextDocument | None:
    if print_info is None or not print_info.pdf_candidates:
        return None
    candidates = print_info.pdf_candidates
    documents = tuple(
        TextDocument(
            url=pdf.url,
            kind="print",
            compare_versions=True,
            required_urls=tuple(
                other.url
                for other in candidates
                if other.url != pdf.url
                and print_part_number(other.name, print_info.number) is not None
            )
            if print_part_number(pdf.name, print_info.number) is not None
            else (),
            amendment_urls=tuple(
                a.url
                for extra in print_info.additional_prints
                if extra.title.strip().casefold().startswith("autopoprawka")
                for a in extra.pdf_candidates[:1]
            ),
            version_basis=(f"sejm/{print_info.term}/print/{print_info.number}",),
        )
        for pdf in candidates
    )
    return documents[0].model_copy(update={"alternatives": documents[1:]})


def _original_proposal(
    bill: Bill, parent: PrintInfo | None, document: TextDocument | None
) -> SejmProposalOrigin | None:
    if (
        parent is None
        or document is None
        or not parent.official_term_confirmed
        or (parent.term, parent.number) != (bill.term, bill.number)
        or len(parent.pdf_candidates) != 1
        or len(document.amendment_urls) != 1
    ):
        return None
    amendments = [
        extra
        for extra in parent.additional_prints
        if extra.title.strip().casefold().startswith("autopoprawka") and extra.pdf_candidates
    ]
    if len(amendments) != 1:
        return None
    proposal = amendments[0]
    if (
        not proposal.official_term_confirmed
        or proposal.term != parent.term
        or proposal.number != f"{parent.number}-A"
        or proposal.official_single_process_parent != parent.number
        or proposal.process_prints != (parent.number,)
        or len(proposal.pdf_candidates) != 1
        or document.amendment_urls != (proposal.pdf_candidates[0].url,)
    ):
        return None
    return SejmProposalOrigin(parent.term, parent.number, proposal.number, proposal.process_prints)


def _representation_origin(
    bill: Bill, info: PrintInfo | None, document: TextDocument | None
) -> SejmRepresentationOrigin | None:
    if (
        info is None
        or document is None
        or (bill.term, bill.number) != (info.term, info.number)
        or not info.official_term_confirmed
        or info.official_single_process_parent != bill.number
        or info.process_prints != (bill.number,)
        or not 1 <= bill.term <= 99
        or re.fullmatch(r"[1-9][0-9]{0,8}", bill.number) is None
    ):
        return None
    base = f"https://api.sejm.gov.pl/sejm/term{bill.term}/prints/{bill.number}/{bill.number}"
    docx = base + "-ustawa.docx"
    if (
        sorted(item.url for item in info.attachments)
        != sorted((base + ".pdf", docx, base + "-uzasadnienie.docx"))
        or document
        != TextDocument(
            url=base + ".pdf",
            kind="print",
            compare_versions=True,
            version_basis=(f"sejm/{bill.term}/print/{bill.number}",),
        )
        or any(
            item.title.strip().casefold().startswith("autopoprawka")
            for item in info.additional_prints
        )
    ):
        return None
    return SejmRepresentationOrigin(
        bill.term, bill.number, docx, hashlib.sha256(info.model_dump_json().encode()).hexdigest()
    )


def _adoption_origin(
    bill: Bill, detail: ProcessDetail, document: TextDocument | None
) -> SejmAdoptionOrigin | None:
    if (
        document is None
        or document.kind != "text_after3"
        or (detail.term, detail.number) != (bill.term, bill.number)
        or detail.document_type_enum is not DocumentType.BILL
        or not 1 <= detail.term <= 99
        or re.fullmatch(r"[1-9][0-9]{0,8}", detail.number) is None
        or document.url != sejm_adopted_text_url(detail.term, detail.number)
    ):
        return None
    matches = [
        stage for stage in flatten_stages(detail.stages) if stage.text_after3 == document.url
    ]
    if len(matches) != 1:
        return None
    (stage,) = matches
    evidence = reading_evidence(stage)
    if (
        stage.date is None
        or evidence.state is not DecisionState.KNOWN
        or evidence.reading is not ReadingOutcome.PASSED
    ):
        return None
    predecessor = None
    index = next((i for i, item in enumerate(detail.stages) if item is stage), None)
    if index is not None:
        before = detail.stages[:index]
        prior = _committee_draft_origin(bill, detail, latest_text_document(before), stages=before)
        if prior is not None and prior.report_date < stage.date:
            predecessor = prior
    return SejmAdoptionOrigin(detail.term, detail.number, stage, predecessor)


def _committee_draft_origin(
    bill: Bill,
    detail: ProcessDetail,
    document: TextDocument | None,
    *,
    stages: tuple[Stage, ...] | None = None,
) -> SejmCommitteeDraftOrigin | None:
    if (
        document is None
        or document.kind != "committee_report"
        or (detail.term, detail.number) != (bill.term, bill.number)
        or detail.term != 10
        or detail.document_type_enum is not DocumentType.BILL
        or re.fullmatch(r"[1-9][0-9]{0,8}", detail.number) is None
    ):
        return None
    matches = [
        stage
        for stage in flatten_stages(detail.stages if stages is None else stages)
        if stage.report_file == document.url
    ]
    if len(matches) != 1:
        return None
    (stage,) = matches
    if (
        not stage.carries_bill_text
        or stage.proposal != "załączony projekt ustawy"
        or stage.date is None
        or stage.print_number is None
        or stage.print_number == detail.number
        or re.fullmatch(r"[1-9][0-9]{0,8}", stage.print_number) is None
    ):
        return None
    origin = SejmCommitteeDraftOrigin(detail.term, detail.number, stage.print_number, stage.date)
    return origin if origin.url == document.url else None


class SejmTextSource:
    """Numbered prints: the process (metadata, stages) and the print's main PDF."""

    def __init__(
        self, gateway: SejmGateway, *, consultation_documents: ConsultationDocuments | None = None
    ) -> None:
        self._gateway = gateway
        self._consultation_documents = consultation_documents

    def locate(self, bill: Bill) -> LocatedText:
        detail = self._gateway.get_process(bill.term, bill.number)
        document = latest_text_document(detail.stages)
        proposal = None
        representation = None
        if document is None:
            info = fetch_print(self._gateway, bill)
            document = original_document(info)
            if (detail.term, detail.number) == (bill.term, bill.number):
                proposal = _original_proposal(bill, info, document)
                if detail.document_type_enum is DocumentType.BILL and proposal is None:
                    representation = _representation_origin(bill, info, document)
        return LocatedText(
            summary=detail,
            stages=detail.stages,
            document=document,
            sejm_origin=proposal
            or representation
            or _adoption_origin(bill, detail, document)
            or _committee_draft_origin(bill, detail, document),
        )

    def supporting_documents(self, bill: Bill, purpose: ReviewPurpose) -> tuple[ReviewSource, ...]:
        if purpose == "commission_review":
            sources = parliamentary_commission_sources(bill)
            current = latest_text_document(bill.stages)
            if current is not None:
                sources += (
                    ReviewSource(identity="project/current", document=current, role="project_text"),
                )
            return sources + _commission_comparison(bill)
        sub = bill.submission
        if self._consultation_documents is None or sub is None or not sub.consultation_results:
            return ()
        return self._consultation_documents.read(sub)

    def newer(
        self, bill: Bill, detail: ProcessDetail, print_info: PrintInfo | None
    ) -> TextDocument | None:
        """The document to re-analyse from, if the bill text changed since the stored analysis:
        a committee report with the amended text, the text after the 3rd reading, or an updated
        print.

        The text after a third reading that adopted what it was given — no amendments, no
        minority motions — is the analysed text again, and is not read a second time.
        """
        record = bill.analysis
        if record is None:
            return None
        candidate = latest_text_document(detail.stages) or original_document(print_info)
        if candidate is None:
            return None
        if candidate.kind == "text_after3" and third_reading_kept_the_text(detail.stages):
            voted = latest_text_document(detail.stages, before_third_reading=True)
            voted = voted or original_document(print_info)
            if voted is not None and voted.url == record.source_url:
                return None
        if candidate.url != record.source_url:
            return candidate
        checked = record.source_checked_at or record.created_at
        if candidate.amendment_urls and print_info is not None:
            known = {part.url for part in record.selection.parts} if record.selection else set()
            if any(
                (
                    extra.document_date is not None
                    and extra.document_date > _as_utc(checked).date()
                    or extra.change_date is not None
                    and _as_utc(extra.change_date) > _as_utc(checked)
                )
                and any(
                    pdf.url in candidate.amendment_urls and pdf.url not in known
                    for pdf in extra.pdf_candidates
                )
                for extra in print_info.additional_prints
            ):
                return candidate
        if (
            print_info is not None
            and print_info.change_date is not None
            and _as_utc(print_info.change_date) > _as_utc(checked)
        ) or (
            candidate.kind in ("committee_report", "text_after3")
            and _as_utc(detail.change_date) > _as_utc(checked)
        ):
            return candidate
        return None


class MetadataOnlySource:
    """Bills without a readable text: the model works from title and description."""

    def locate(self, bill: Bill) -> LocatedText:
        return LocatedText()

    def supporting_documents(self, bill: Bill, purpose: ReviewPurpose) -> tuple[ReviewSource, ...]:
        return ()


class SubmissionTextSource:
    """Bills the Sejm has received but not numbered yet (`RPW/…`): the file on orka.sejm.gov.pl.

    There is no process to read at this stage — `/bills` is all the metadata there is — so this
    locates the document and nothing else. The address is built from the RPW number by the
    convention `submission_pdf_url` knows.
    """

    def __init__(
        self,
        base_url: str = ORKA_BASE_URL,
        *,
        consultation_documents: ConsultationDocuments | None = None,
    ) -> None:
        self._base_url = base_url
        self._consultation_documents = consultation_documents

    def locate(self, bill: Bill) -> LocatedText:
        url = submission_pdf_url(bill.term, bill.number, base_url=self._base_url)
        return LocatedText(document=TextDocument(url=url, kind="print"))

    def supporting_documents(self, bill: Bill, purpose: ReviewPurpose) -> tuple[ReviewSource, ...]:
        sub = bill.submission
        if self._consultation_documents is None or sub is None or not sub.consultation_results:
            return ()
        return self._consultation_documents.read(sub)


class SejmTextIdentity:
    def __init__(self, orka_base_url: str = ORKA_BASE_URL) -> None:
        self._orka_base_url = orka_base_url

    def same_text(self, bill: Bill, previous: AnalysisRecord, document: TextDocument) -> bool:
        """The original druk republishes its BILL submission: 524 of 524 term-10 pairs."""
        sub = bill.submission
        if sub is None or not sub.is_bill or document.kind != "print":
            return False
        if previous.text_source not in FULL_TEXT_SOURCES:
            return False
        original = submission_pdf_url(bill.term, sub.number, base_url=self._orka_base_url)
        return previous.source_url == original and document.url != original


class RclTextSource:
    """Government projects on RCL: the newest bill text with its uzasadnienie and OSR, as
    separate files (no network: the project page was read by discovery or tracking)."""

    def locate(self, bill: Bill) -> LocatedText:
        """The project's own documents; an empty result (nothing readable, a legacy .doc alone)
        sends the bill to a metadata-only analysis."""
        project = bill.rcl
        if project is None:
            return LocatedText()
        project.require_supported_type()
        if project.is_regulation and bill.act is not None and bill.act.text_pdf_url:
            return LocatedText(
                document=TextDocument(
                    url=bill.act.text_pdf_url, kind="rcl", regulation=True, compare_versions=True
                )
            )
        documents = project.text_documents()
        if "bill" not in documents:
            return LocatedText()
        main = documents["bill"]
        stage = next(
            st
            for st in reversed(project.reached_stages)
            if any(d.id == main.id for d in project.stage_documents(st))
        )
        available = [d for d in project.stage_documents(stage) if d.readable]

        def candidate(doc: RclDocument) -> TextDocument:
            source_stage = next(
                st
                for st in reversed(project.reached_stages)
                if any(d.id == doc.id for d in project.stage_documents(st))
            )
            source_documents = [d for d in project.stage_documents(source_stage) if d.readable]
            extras = tuple(
                min(
                    matches,
                    key=lambda d: (
                        "nowy tekst" not in d.name.lower(),
                        text_rank(d.name, d.extension, regulation=project.is_regulation),
                        d.url,
                    ),
                ).url
                for role in ("justification", "osr")
                if (
                    matches := [
                        d
                        for d in source_documents
                        if text_role(d.name, regulation=project.is_regulation) == role
                        and d.id != doc.id
                        and d.created == doc.created
                        and not _rcl_link_conflict(project, d)
                    ]
                )
            )
            return TextDocument(
                url=doc.url,
                kind="rcl",
                regulation=project.is_regulation,
                compare_versions=True,
                normative_urls=tuple(
                    d.url
                    for d in source_documents
                    if d.id != doc.id
                    and d.created == doc.created
                    and (
                        normative_name(d.name)
                        or (project.is_regulation and regulation_annex_name(d.name))
                    )
                    and not _rcl_link_conflict(project, d)
                ),
                extra_urls=extras,
                amendment_urls=tuple(
                    dict.fromkeys(
                        d.url
                        for st in project.reached_stages
                        for d in project.stage_documents(st)
                        if d.readable
                        and d.id != doc.id
                        and "autopoprawka" in d.name.casefold()
                        and not _rcl_link_conflict(project, d)
                        and (doc.created is None or d.created is None or d.created >= doc.created)
                    )
                ),
                version_basis=(f"rcl/{project.id}/stage/{source_stage.id}", doc.name),
                official_link_conflict=_rcl_link_conflict(project, doc),
            )

        alternatives = tuple(
            candidate(d)
            for d in sorted(available, key=lambda d: d.url)
            if d.id != main.id
            and (
                text_role(d.name, regulation=project.is_regulation) == "bill"
                or "autopoprawka" in d.name.casefold()
            )
        )
        submitted_for_signature = (
            project.is_regulation
            and stage.is_signature_referral
            and re.search(r"\(\s*do podpisu\s*\)(?:\.[a-z]+)?\s*$", main.name, re.IGNORECASE)
        )
        if not submitted_for_signature and any(
            doc.id == main.id for doc in stage.loose_documents or ()
        ):
            filed = project.model_copy(
                update={
                    "stages": tuple(
                        st.model_copy(update={"loose_documents": ()}) for st in project.stages
                    )
                }
            ).text_documents()
            previous = filed.get("bill")
            if previous is not None and previous.url not in {
                main.url,
                *(doc.url for doc in alternatives),
            }:
                alternatives = (*alternatives, candidate(previous))
        return LocatedText(
            document=candidate(main).model_copy(update={"alternatives": alternatives})
        )

    def supporting_documents(self, bill: Bill, purpose: ReviewPurpose) -> tuple[ReviewSource, ...]:
        project = bill.rcl
        if project is None:
            return ()
        if purpose == "commission_review":
            return self._commission_sources(bill)
        if purpose != "consultation_review":
            return ()
        documents = tuple(
            document for document in consultation_response_candidates(project) if document.readable
        )
        if not documents:
            return ()
        result = tuple(
            ReviewSource(
                identity=f"rcl/{document.id}",
                document=TextDocument(url=document.url, kind="rcl"),
                role="response",
                author=document.author or "",
            )
            for document in documents
        )
        current = project.text_documents().get("bill")
        previous = bill.analysis
        if current is not None:
            result += (
                ReviewSource(
                    identity=f"rcl/{current.id}",
                    document=TextDocument(url=current.url, kind="rcl"),
                    role="project_text",
                ),
            )
        saved_review = bill.consultation_review
        baseline = (
            next(
                (doc for doc in saved_review.context.documents if doc.role == "comparison_text"),
                None,
            )
            if saved_review
            else None
        )
        if baseline is not None:
            snapshot = baseline.model_copy(update={"role": "comparison_text"})
            result += (
                ReviewSource(
                    identity=snapshot.identity,
                    document=TextDocument(url=snapshot.url, kind="rcl"),
                    role="comparison_text",
                    snapshot=snapshot,
                ),
            )
        elif previous is not None and previous.source_url and previous.text_sha256:
            result += (
                ReviewSource(
                    identity="comparison/" + previous.text_sha256,
                    document=TextDocument(url=previous.source_url, kind="rcl"),
                    role="comparison_text",
                    expected_digest=previous.text_sha256,
                ),
            )
        return result

    def _commission_sources(self, bill: Bill) -> tuple[ReviewSource, ...]:
        project = bill.rcl
        if project is None or not any(stage.is_review_body for stage in project.reached_stages):
            return ()
        sources = commission_sources(bill)
        current = self.locate(bill).document
        if current is not None:
            sources += (
                ReviewSource(
                    identity="project/current",
                    document=current,
                    role="project_text",
                    revision=str(project.modified),
                ),
            )
        return sources + _commission_comparison(bill)


class TextSources:
    """Routes a bill to the source of its text."""

    def __init__(
        self,
        sejm: TextSource,
        *,
        rcl: TextSource | None = None,
        submissions: TextSource | None = None,
        metadata: TextSource | None = None,
    ) -> None:
        self._sejm = sejm
        self._metadata = metadata or MetadataOnlySource()
        self._rcl = rcl or self._metadata
        self._submissions = submissions or self._metadata

    def locate(self, bill: Bill) -> LocatedText:
        if bill.is_rcl:
            return self._rcl.locate(bill)
        if bill.has_process:
            return self._sejm.locate(bill)
        if bill.is_pre_print:
            return self._submissions.locate(bill)
        return self._metadata.locate(bill)

    def supporting_documents(self, bill: Bill, purpose: ReviewPurpose) -> tuple[ReviewSource, ...]:
        if purpose == "act_application":
            act = bill.act
            if act is None or act.text_pdf_url is None:
                return ()
            return (
                ReviewSource(
                    identity=act.eli,
                    document=TextDocument(url=act.text_pdf_url, kind="final_act"),
                    role="final_act",
                ),
            )
        source = self._rcl if bill.is_rcl else self._sejm if bill.has_process else self._submissions
        return source.supporting_documents(bill, purpose)


def _as_utc(value: datetime) -> datetime:
    """Naive datetimes in our own records are UTC; API timestamps arrive already aware."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _commission_comparison(bill: Bill) -> tuple[ReviewSource, ...]:
    prior = bill.commission_review
    comparison = (
        next((doc for doc in prior.context.documents if doc.role == "comparison_text"), None)
        if prior
        else None
    )
    if comparison is not None:
        return (
            ReviewSource(
                identity=comparison.identity,
                role="comparison_text",
                document=TextDocument(url=comparison.url, kind="print"),
                snapshot=comparison,
            ),
        )
    record = bill.analysis
    if record is not None and record.source_url and record.text_sha256:
        return (
            ReviewSource(
                identity="comparison/" + record.text_sha256,
                role="comparison_text",
                document=TextDocument(url=record.source_url, kind="print"),
                expected_digest=record.text_sha256,
            ),
        )
    return ()
