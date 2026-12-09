"""Government bills before the Sejm: the Rządowy Proces Legislacyjny (legislacja.rcl.gov.pl).

A project page lists up to 14 stages, each reached one with a catalog of folders. No I/O here:
`adapters/rcl_html.py` turns the HTML into these models. `StageGroup` says where in the
government path a stage sits.
"""

import datetime as dt
import hashlib
import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from lexinform.errors import UnsupportedRclProjectError
from lexinform.models.enums import BILL_DOCUMENT_TYPE, RCL_PREFIX, ApplicantType, DocumentType
from lexinform.models.sejm import ProcessSummary, Stage

RCL_BASE_URL = "https://legislacja.rcl.gov.pl"
RCL_STAGE_TYPE = "RclStage"
# `xml` is Word's Flat OPC, which ministries file a draft as; see `FlatOpcTextExtractor`.
READABLE_EXTENSIONS = frozenset({"pdf", "docx", "docm", "doc", "odt", "xml", "zip"})
OPEN_STATUS = "otwarty"
_TERM_LABELS = {
    label: n
    for n, label in enumerate(
        ("I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII", "XIII"), 1
    )
}

StageState = Literal["not_started", "reached", "active"]
FolderKind = Literal["project", "letters", "positions", "response", "conference", "other"]
TextRole = Literal["bill", "justification", "osr"]
StageGroup = Literal["opinions", "committees", "council", "sejm"]

_STAGE_NAME = re.compile(r"^\s*(\d+)\.\s*(.+?)\s*$")
_REGULATION_TITLE = re.compile(r"^(?:projekt\s+)?rozporządzeni[ae]\b", re.I)
_NON_BILL_TITLE = re.compile(r"^(?:projektu?\s+)?(uchwał[ay]|zarządzeni[ae])\b")


def is_regulation_title(title: str) -> bool:
    return _REGULATION_TITLE.match(title.strip()) is not None


def unsupported_project_kind(title: str) -> str | None:
    """Exclude explicit leading act types; unusual statute titles stay eligible."""
    match = _NON_BILL_TITLE.match(title.strip().casefold())
    if match is None:
        return None
    word = match[1]
    return "uchwała" if word.startswith("uchwał") else "zarządzenie"


def rcl_number(project_id: int) -> str:
    """The `bills.number` of an RCL project: `RCL/12414100`."""
    return f"{RCL_PREFIX}{project_id}"


def rcl_project_id(number: str) -> int:
    return int(number.removeprefix(RCL_PREFIX))


def project_web_url(project_id: int) -> str:
    return f"{RCL_BASE_URL}/projekt/{project_id}"


def rcl_num_key(value: str) -> str:
    """An `RM-0610-126-26` number as `find_print_by_rcl_num` compares it: spacing and case aside."""
    return "".join(value.split()).upper()


def normalize_wykaz_number(value: str | None) -> str | None:
    """`UD 247` and `UD247` are the same entry of the wykaz prac legislacyjnych."""
    if value is None:
        return None
    compact = "".join(value.split()).upper()
    return compact or None


class RclDocument(BaseModel):
    """One file in a stage folder (projekt, uzasadnienie, OSR, a letter, a submitted opinion)."""

    model_config = ConfigDict(frozen=True)

    id: int
    name: str
    url: str
    created: dt.date | None = None
    author: str | None = None

    @property
    def extension(self) -> str:
        tail = self.url.rsplit("/", 1)[-1]
        return tail.rsplit(".", 1)[-1].lower() if "." in tail else ""

    @property
    def readable(self) -> bool:
        return self.extension in READABLE_EXTENSIONS


class RclFolder(BaseModel):
    """A named folder inside a stage catalog."""

    model_config = ConfigDict(frozen=True)

    id: int
    name: str
    modified: dt.date | None = None
    documents: tuple[RclDocument, ...] = ()

    @property
    def kind(self) -> FolderKind:
        name = self.name.lower()
        if name.startswith("projekt"):
            return "project"
        if name.startswith("pisma kierujące"):
            return "letters"
        if name.startswith("stanowiska zgłoszone"):
            return "positions"
        if name.startswith("odniesienie się"):
            return "response"
        if "konferencja" in name:
            return "conference"
        return "other"


class RclStage(BaseModel):
    """One node of the project timeline; `folders` are known only after the catalog was read.

    `catalog_read` is that reading, and not the same question as "are there folders": 1,098 of the
    corpus's 4,307 reached stages have none after being read whole, so emptiness cannot say
    whether anybody opened the page. A stage from an older dump reads as unread and is fetched
    once.
    """

    model_config = ConfigDict(frozen=True)

    id: int
    number: int
    name: str
    state: StageState = "not_started"
    started: dt.date | None = None
    ended: dt.date | None = None
    modified: dt.date | None = None
    folders: tuple[RclFolder, ...] = ()
    loose_documents: tuple[RclDocument, ...] | None = None
    """None marks a legacy catalog not yet checked for unfiled documents."""
    catalog_read: bool = False

    @property
    def reached(self) -> bool:
        return self.state != "not_started"

    @property
    def is_consultation(self) -> bool:
        return "konsultacje publiczne" in self.name.lower()

    @property
    def is_sejm(self) -> bool:
        return "do sejmu" in self.name.lower()

    @property
    def is_signature_referral(self) -> bool:
        return self.name.casefold().startswith("skierowanie projektu do podpisu")

    @property
    def is_legal_commission(self) -> bool:
        return "komisja prawnicza" in self.name.lower()

    @property
    def is_review_body(self) -> bool:
        return bool(re.search(r"komisj|komitet|rada legislacyjna|zespół", self.name, re.I))

    @property
    def group(self) -> StageGroup:
        name = self.name.lower()
        if self.is_sejm:
            return "sejm"
        if "rada ministrów" in name or "notyfikacja" in name:
            return "council"
        if "komitet" in name or "komisja prawnicza" in name:
            return "committees"
        return "opinions"

    def folder(self, kind: FolderKind) -> RclFolder | None:
        return next((f for f in self.folders if f.kind == kind), None)

    def documents(self, kind: FolderKind) -> tuple[RclDocument, ...]:
        folder = self.folder(kind)
        return folder.documents if folder else ()

    def project_documents(self, *, regulation: bool = False) -> tuple[RclDocument, ...]:
        """Unfiled files need an explicit text role; invitations and minutes are not bill text."""
        loose = tuple(
            doc
            for doc in self.loose_documents or ()
            if not re.search(
                r"(?:^|[-_])\s*(?:zaproszen|protok[oó][łl]|uwagi|stanowisk)", doc.name, re.I
            )
            and (
                (regulation and text_role(doc.name, regulation=True) is not None)
                or (
                    not regulation
                    and names_a_bill(doc.name)
                    and re.search(r"\bprojekt\b", doc.name, re.I)
                )
                or text_role(doc.name, regulation=regulation) in {"justification", "osr"}
            )
        )
        return self.documents("project") + (
            loose if "bill" in _classify(list(loose), regulation=regulation) else ()
        )

    def consultation_letter(self) -> RclDocument | None:
        """The pismo kierujące projekt do konsultacji, wherever the ministry filed it.

        Its own folder first, then "Projekt": 3 of the 603 corpus projects whose consultation
        catalog was read leave "Pisma kierujące" empty and file the letter beside the bill, and
        the card then goes out with neither the deadline nor the address. The fallback asks
        `text_role` and not the name, because a name saying "pismo" can be the bill.
        """
        letters = self.consultation_letters()
        return letters[0] if letters else None

    def consultation_letters(self) -> tuple[RclDocument, ...]:
        """Every candidate letter in order: its own folder, then a "pismo" filed beside the bill."""
        own = tuple(d for d in self.documents("letters") if d.readable)
        beside = tuple(
            d
            for d in self.documents("project")
            if d.readable and "pismo" in d.name.lower() and text_role(d.name) is None
        )
        return own + beside


class RclConsultation(BaseModel):
    """What the consultation letter (pismo kierujące) told us, plus what the folders show."""

    model_config = ConfigDict(frozen=True)

    letter_url: str | None = None
    letter_date: dt.date | None = None
    days: int | None = None
    deadline: dt.date | None = None
    email: str | None = None
    positions: int = 0
    response_published: bool = False
    # Every letter already read, so a closing or extension notice is fetched once, not each run.
    letters_read: tuple[str, ...] = ()
    letter_parser: int = 0  # `rcl_letters.LETTER_PARSER` the letters were read with

    def is_open(self, today: dt.date) -> bool:
        return self.deadline is not None and self.deadline >= today

    @property
    def results_published(self) -> bool:
        return self.positions > 0 or self.response_published


class RclProjectSummary(BaseModel):
    """One row of the project list; a date the parser does not recognise is None rather than
    "very old", which would stop the walk through the listing."""

    model_config = ConfigDict(frozen=True)

    id: int
    title: str
    applicant: str
    wykaz_number: str | None = None
    created: dt.date | None = None
    modified: dt.date | None = None

    @property
    def web_url(self) -> str:
        return project_web_url(self.id)


class RclProject(BaseModel):
    """A project page with its timeline; stage folders are filled in for reached stages.

    `term_label` is the Sejm term in Roman numerals ("X"), `rm_number` the RM-0610-139-26 the
    project gets when it goes to the Sejm, and `print_number` the druk, stamped by Sejm discovery
    once it appears.
    """

    model_config = ConfigDict(frozen=True)

    id: int
    title: str
    applicant: str
    wykaz_number: str | None = None
    wykaz_url: str | None = None
    created: dt.date
    modified: dt.date
    departments: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    status: str = OPEN_STATUS
    eu_note: str | None = None
    term_label: str | None = None
    rm_number: str | None = None
    sejm_url: str | None = None
    print_number: str | None = None
    published_eli: str | None = Field(default=None, exclude_if=lambda value: value is None)
    stages: tuple[RclStage, ...] = ()
    consultation: RclConsultation | None = None
    consultation_attempts: int = 0

    def require_supported_type(self) -> None:
        kind = unsupported_project_kind(self.title)
        if kind is not None:
            raise UnsupportedRclProjectError(self.number, kind)

    @property
    def number(self) -> str:
        return rcl_number(self.id)

    @property
    def web_url(self) -> str:
        return project_web_url(self.id)

    @property
    def comment_url(self) -> str:
        return f"{self.web_url}/komentarz"

    @property
    def is_regulation(self) -> bool:
        return is_regulation_title(self.title)

    @property
    def awaiting_publication(self) -> bool:
        return self.is_regulation and any(
            st.reached and "do ogłoszenia" in st.name.casefold() for st in self.stages
        )

    @property
    def is_open(self) -> bool:
        return self.status.strip().lower() == OPEN_STATUS

    @property
    def is_over(self) -> bool:
        """Closed on RCL without reaching the Sejm: the government dropped the project."""
        if self.is_regulation:
            return self.status.strip().casefold() == "wycofany" and self.published_eli is None
        return not self.is_open and not self.sent_to_sejm

    @property
    def sejm_term(self) -> int | None:
        return _TERM_LABELS.get((self.term_label or "").strip().upper())

    def history_on_arrival(self, *, term: int, term_started: dt.date | None) -> bool:
        """Of a past Sejm term, its timeline still since this term began: RCL re-dates such rows."""
        source_term = self.sejm_term
        if source_term is None or source_term >= term or term_started is None:
            return False
        moved = [st.modified for st in self.stages if st.modified is not None]
        return max([self.modified, *moved]) < term_started

    @property
    def reached_stages(self) -> tuple[RclStage, ...]:
        return tuple(st for st in self.stages if st.reached)

    @property
    def current_stage(self) -> RclStage | None:
        """The furthest active stage: RCL leaves an earlier one active (6 of 46 projects)."""
        active = next((st for st in reversed(self.stages) if st.state == "active"), None)
        if active is not None:
            return active
        reached = self.reached_stages
        return reached[-1] if reached else None

    @property
    def consultation_stage(self) -> RclStage | None:
        return next((st for st in self.stages if st.is_consultation and st.reached), None)

    @property
    def sent_to_sejm(self) -> bool:
        return not self.is_regulation and (
            self.rm_number is not None or any(st.is_sejm and st.reached for st in self.stages)
        )

    def with_stage(self, stage: RclStage) -> RclProject:
        """A copy with one timeline node replaced by its catalog version."""
        stages = tuple(stage if st.id == stage.id else st for st in self.stages)
        return self.model_copy(update={"stages": stages})

    def without_documents(self) -> RclProject:
        """The skeleton kept for a project the pipeline gave up on: timeline, metadata and the
        consultation, but no folders or documents (most of the bytes, never read again)."""
        stages = tuple(
            st.model_copy(update={"folders": (), "loose_documents": ()}) for st in self.stages
        )
        return self.model_copy(update={"stages": stages})

    def text_documents(self) -> dict[TextRole, RclDocument]:
        """The newest readable bill text with its uzasadnienie and OSR.

        Later stages carry newer versions of the text (after Komisja Prawnicza, after the Rada
        Ministrów), so the last reached stage with a "Projekt" folder wins. PDF is preferred over
        DOCX when a file is published in both formats.
        """
        for stage in reversed(self.reached_stages):
            documents = [d for d in self.stage_documents(stage) if d.readable]
            if documents:
                classified = _classify(documents, regulation=self.is_regulation)
                if not self.is_regulation or "bill" in classified:
                    return classified
        return {}

    def stage_documents(self, stage: RclStage) -> tuple[RclDocument, ...]:
        current = self.current_stage
        if (current is not None and current.id == stage.id and current.is_legal_commission) or (
            self.is_regulation and stage.is_signature_referral
        ):
            return stage.project_documents(regulation=self.is_regulation)
        return stage.documents("project")


def _classify(
    documents: list[RclDocument], *, regulation: bool = False
) -> dict[TextRole, RclDocument]:
    bills = [d for d in documents if text_role(d.name, regulation=regulation) == "bill"]
    main = (
        min(bills, key=lambda d: _version_rank(d, regulation=regulation))
        if bills
        else None
        if regulation
        else _bill_of_last_resort(documents)
    )
    if main is None:
        return {
            role: min(candidates, key=_version_rank)
            for role in ("justification", "osr")
            if (
                candidates := [
                    d for d in documents if text_role(d.name, regulation=regulation) == role
                ]
            )
        }
    picked: dict[TextRole, RclDocument] = {"bill": main}
    for role in ("justification", "osr"):
        candidates = [
            d
            for d in documents
            if text_role(d.name, regulation=regulation) == role and d.url != main.url
        ]
        if main.created is not None:
            candidates = [d for d in candidates if d.created == main.created]
        if candidates:
            picked[role] = min(candidates, key=_version_rank)
    return picked


def _version_rank(
    document: RclDocument, *, regulation: bool = False
) -> tuple[int, int, int, int, str]:
    explicit = bool(re.search(r"nowy[\s_]+tekst", document.name, re.I))
    date = document.created.toordinal() if document.created else 0
    return (
        not explicit,
        -date,
        *text_rank(document.name, document.extension, regulation=regulation),
        document.url,
    )


def _bill_of_last_resort(documents: list[RclDocument]) -> RclDocument | None:
    """The bill when no file in the folder calls itself one.

    Of the corpus's 824 projects with readable files in their newest "Projekt" folder, nine end
    with no bill: six publish it in one file with the uzasadnienie, which `text_role` tests first,
    and three file it as a numbered appendix, which the appendix rule drops. Reached only where
    the answer would otherwise be nothing, so it changes no project with a recognised bill.
    """
    candidates = [d for d in documents if text_role(d.name) != "osr" and names_a_bill(d.name)]
    return min(candidates, key=_version_rank) if candidates else None


def names_a_bill(name: str) -> bool:
    """Recognize explicit bill names even when the file is marked as an appendix."""
    lowered = name.lower()
    return bool(_BILL_RE.search(lowered)) and not _NOT_A_TEXT_RE.search(
        _APPENDIX_RE.sub(" ", lowered)
    )


_OSR_RE = re.compile(r"(?:^|[^a-ząćęłńóśźż])osr(?:$|[^a-ząćęłńóśźż])|ocena skutk")
_NOT_A_TEXT_RE = re.compile(
    # Measured on the "Projekt" folders and packages of the followed projects (13 Sept 2026):
    # every kind below is published beside the bill and none of it is the bill. "protokół" is
    # deliberately not here — a bill ratifying a Protokół is a bill — and neither is "raport"
    # on its own, for "o raportowaniu"; the rejected-comments tables come as "zestawienie".
    # A package names its members with underscores where the folder uses spaces, so every
    # multi-word pattern has to accept both.
    # "opinia" is word-bounded because "opiniowanie" is a stage, and a file called
    # "projekt - opiniowanie.pdf" is the bill as published for it.
    r"tabel|(?:tabela|tabeli)[\s_]+zgodno|załącznik|zalacznik|zał\.|pismo|rozdzielnik"
    r"|rozbieżno|rozbiezno|raport[\s_]+z|zestawienie|formatka|wyliczenia|akty[\s_]+wykonawcze"
    r"|autopoprawka|(?<![a-ząćęłńóśźż])opinia(?![a-ząćęłńóśźż])|materia[łl][\s_]+uzupe[łl]niaj"
)
# A ministry that files the bill as an attachment to its letter says which is which in a tag at
# the end of the name: "załącznik do pismo 07.08.2026 uzgodnienia [projekt].pdf". The tag is the
# one part of such a name that is about the document rather than about its envelope.
_APPENDIX_RE = re.compile(r"załącznik|zalacznik|zał\.")


def regulation_annex_name(name: str) -> bool:
    return bool(re.search(r"za[łl][aą]cznik.*do (?:projektu )?rozporz[aą]dzenia", name, re.I))


_ROLE_TAG_RE = re.compile(r"\[\s*(projekt|uzasadnienie|osr)\s*\]")
_TAGGED_ROLE: dict[str, TextRole] = {
    "projekt": "bill",
    "uzasadnienie": "justification",
    "osr": "osr",
}
_BILL_RE = re.compile(r"projekt|ustaw")
_REGULATION_NAME = re.compile(r"(?:^|[\W_])(?:projekt|rozporz[aą]dzeni[ae])(?:$|[\W_])")
_REGULATION_PACKAGE = re.compile(r"^RM-\d+-\d+-\d{2,4}\.zip$", re.I)
_FORMAT_RANK = {"pdf": 0, "docx": 1, "docm": 2, "doc": 3, "odt": 4, "xml": 5, "zip": 8}


def text_role(name: str, *, regulation: bool = False) -> TextRole | None:
    """What a file of a "Projekt" folder (or of a zip package) is, by its name: the bill, its
    uzasadnienie, the OSR, or None for what is not one. A name saying nothing is taken for the
    bill. An appendix is ruled out before the OSR is recognised, or "załącznik do OSR" would
    stand in the OSR's place; a tag in brackets beats everything, being the ministry saying so.
    """
    lowered = name.lower()
    tagged = _ROLE_TAG_RE.search(lowered)
    if tagged is not None:
        return _TAGGED_ROLE[tagged.group(1)]
    if regulation:
        if regulation_annex_name(name):
            return None
        if not _NOT_A_TEXT_RE.search(_APPENDIX_RE.sub(" ", lowered)):
            if "uzasad" in lowered:
                return "justification"
            if _OSR_RE.search(lowered):
                return "osr"
            if _REGULATION_NAME.search(lowered) or _REGULATION_PACKAGE.fullmatch(name):
                return "bill"
        return None
    if re.search(r"\brozp(?:[.\s_]|orz[aą]dze)", lowered):
        return None
    if "uzasad" in lowered:
        return "justification"
    if _NOT_A_TEXT_RE.search(lowered):
        return None
    if _OSR_RE.search(lowered):
        return "osr"
    return "bill"


def text_rank(name: str, extension: str, *, regulation: bool = False) -> tuple[int, int]:
    """How good a file is as the text of its role: a name that calls itself the bill ("projekt
    ustawy") beats one that only fails to say what it is (a note, an information sheet), and PDF
    beats the Word formats, which beat a zip package."""
    heading = _REGULATION_NAME if regulation else _BILL_RE
    return (0 if heading.search(name.lower()) else 1, _FORMAT_RANK.get(extension, 9))


def _rank(document: RclDocument) -> tuple[int, int]:
    return text_rank(document.name, document.extension)


def _format_rank(document: RclDocument) -> int:
    return _rank(document)[1]


def parse_stage_label(text: str) -> tuple[int, str]:
    """`" 3. Konsultacje publiczne"` -> `(3, "Konsultacje publiczne")`."""
    match = _STAGE_NAME.match(text)
    if match is None:
        raise ValueError(f"not a stage label: {text!r}")
    return int(match.group(1)), " ".join(match.group(2).split())


def rcl_stages(project: RclProject) -> tuple[Stage, ...]:
    """Reached stages as generic `Stage` nodes, so that storage, diffing and the "new stages"
    block of an update work unchanged. The state and the modification date stay out of the
    fingerprint: uploads into a stage folder are not "news" by themselves."""
    return tuple(
        Stage(stage_name=f"{st.number}. {st.name}", stage_type=RCL_STAGE_TYPE, date=st.started)
        for st in project.reached_stages
    )


def process_summary(project: RclProject, *, term: int) -> ProcessSummary:
    """The `bills` row summary of an RCL project (no Sejm process exists yet).

    `change_date` is the project's last modification at midnight UTC: discovery refreshes it from
    the list, and tracking picks up bills changed since the last run by it.
    """
    project.require_supported_type()
    documents = project.text_documents()
    dated = [d.created for d in documents.values() if d.created]
    about = "; ".join([*project.keywords, *project.departments])
    if project.eu_note:
        about = f"{about}. {project.eu_note}" if about else project.eu_note
    return ProcessSummary(
        term=term,
        number=project.number,
        title=project.title,
        description=about or None,
        document_type="projekt rozporządzenia" if project.is_regulation else BILL_DOCUMENT_TYPE,
        document_type_enum=DocumentType.OTHER if project.is_regulation else DocumentType.BILL,
        eli=project.published_eli,
        process_start_date=project.created,
        document_date=max(dated) if dated else project.created,
        change_date=dt.datetime.combine(project.modified, dt.time(0, 0), tzinfo=dt.UTC),
        closure_date=project.modified if project.is_over or project.published_eli else None,
        eu_related=project.eu_note is not None or (project.wykaz_number or "").startswith("UC"),
        rcl_num=None if project.is_regulation else project.rm_number,
        rcl_link=project.web_url,
        applicant=ApplicantType.GOVERNMENT,
    )


_CONSULTATION_REPORT_NAME = re.compile(
    r"\b(?:raport|zał(?:ącznik|\.)\s*(?:\d+\s*)?do\s+raportu)\s+z\s+"
    r"(?:przeprowadzonych\s+)?konsult(?:acji\b|\.)",
    re.I,
)


def is_consultation_report_name(name: str) -> bool:
    return bool(_CONSULTATION_REPORT_NAME.search(name.replace("_", " ")))


def consultation_response_candidates(project: RclProject) -> tuple[RclDocument, ...]:
    """Collect filed consultation replies and explicitly named reports on any reached stage."""
    candidates: dict[int, RclDocument] = {}
    for stage in project.reached_stages:
        for folder in stage.folders:
            for document in folder.documents:
                if (
                    (stage.is_consultation and folder.kind == "response")
                    or (
                        (
                            folder.kind not in ("letters", "positions")
                            or document.author == project.applicant
                        )
                        and is_consultation_report_name(document.name)
                    )
                    or (
                        folder.kind == "project"
                        and document.extension == "zip"
                        and (stage.is_review_body or stage.group == "council")
                    )
                ):
                    candidates.setdefault(document.id, document)
        for document in stage.loose_documents or ():
            if is_consultation_report_name(document.name):
                candidates.setdefault(document.id, document)
    return tuple(candidates.values())


def rcl_fingerprint(project: RclProject) -> str:
    """What counts as a change worth an update: stages reached or activated, the folders that
    got their first documents (consultation opened, opinions published), a new text version,
    the project closed or sent to the Sejm."""
    payload = {
        "stages": [
            [st.number, st.state, sorted({f.kind for f in st.folders if f.documents})]
            for st in project.reached_stages
        ],
        "text": sorted(d.id for d in project.text_documents().values()),
        "status": project.status,
        "sejm": project.sent_to_sejm,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
