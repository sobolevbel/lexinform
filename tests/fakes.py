"""In-memory fakes for the ports, used by the service and pipeline tests.

Every fake records what was asked of it (`calls`, `contexts`, `new_bills`, …) so tests assert on
observable behaviour, and can be told to fail like the real system would: `outages` on the
gateway and `outage_on` on the publisher raise the phase-fatal `ServiceUnavailableError`,
`fail_on` raises an ordinary per-bill error.
"""

from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from lexinform.adapters.llm_prompts import PROMPT_VERSION
from lexinform.adapters.publisher_base import Outgoing, RenderingPublisher
from lexinform.adapters.sejm_api import rcl_key
from lexinform.adapters.telegram_format import MessageFormatter
from lexinform.errors import (
    AttachmentTooLargeError,
    DeliveryUncertainError,
    LlmContextExceededError,
    OrkaUnreachableError,
    RclUnavailableError,
    SejmApiUnavailableError,
    SenateActRefusedError,
    SenateUnavailableError,
    TelegramUnavailableError,
    WykazUnavailableError,
)
from lexinform.models import (
    ActInfo,
    AgendaItem,
    Amendments,
    AmendmentsContext,
    AmendmentsRecord,
    Analysis,
    AnalysisRecord,
    BackfillReport,
    BatchRequest,
    BatchResult,
    BatchStatus,
    Bill,
    BillContext,
    BillName,
    BillSubmission,
    Category,
    ChangeContext,
    ChangeReview,
    ChangeReviewRecord,
    ChannelPost,
    CommandOutcome,
    Committee,
    CommitteeSitting,
    DocumentDigest,
    DocumentReview,
    IncomingCommand,
    JointComparison,
    JointContext,
    JointRecord,
    Mp,
    NameContext,
    NameRecord,
    Phase,
    PlenaryVoting,
    PrintInfo,
    ProcessDetail,
    ProcessSummary,
    Publication,
    PublicationKind,
    RclProject,
    RclProjectSummary,
    RclStage,
    RunReport,
    SejmSitting,
    SejmTerm,
    SenateAct,
    SittingNews,
    Stage,
    StatusChange,
    SupplementContext,
    SupplementRecord,
    Triage,
    TriageContext,
    TriageRecord,
    Vote,
    WykazEntry,
)
from lexinform.models.batch import BatchAnswer
from lexinform.models.report import CallKind
from lexinform.ports import PublishResult
from lexinform.sections import MIN_CHARS_PER_PAGE


class MonotonicClock:
    def __init__(self, sleeps: list[float] | None = None) -> None:
        self.elapsed = 0.0
        self.sleeps = sleeps if sleeps is not None else []

    def monotonic(self) -> float:
        return self.elapsed

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.elapsed += seconds


class FixedClock:
    """A clock that moves only when a test tells it to."""

    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 9, 7, 6, 0, tzinfo=UTC)  # a Monday

    def now(self) -> datetime:
        return self.current

    def advance(self, **kwargs: int) -> None:
        self.current += timedelta(**kwargs)


@dataclass
class FakeSejmGateway:
    """`SejmGateway` and `EliGateway` over dictionaries; missing entries raise per-item errors."""

    processes: list[ProcessSummary] = field(default_factory=list)
    details: dict[str, ProcessDetail] = field(default_factory=dict)
    prints: dict[str, PrintInfo] = field(default_factory=dict)
    files: dict[str, bytes] = field(default_factory=dict)
    votings: dict[tuple[int, int], tuple[Vote, ...]] = field(default_factory=dict)
    sitting_votings: dict[int, tuple[PlenaryVoting, ...]] = field(default_factory=dict)
    committees: dict[str, Committee] = field(default_factory=dict)
    mps: tuple[Mp, ...] = ()
    submissions: list[BillSubmission] = field(default_factory=list)
    acts: dict[str, ActInfo] = field(default_factory=dict)
    committee_sittings: dict[str, tuple[CommitteeSitting, ...]] = field(default_factory=dict)
    sittings: list[SejmSitting] = field(default_factory=list)  # with agendas
    terms: list[SejmTerm] = field(
        default_factory=lambda: [SejmTerm(num=10, start=date(2023, 11, 13), current=True)]
    )
    outages: set[str] = field(default_factory=set)  # method names that behave as "API down"
    calls: list[str] = field(default_factory=list)

    def _called(self, method: str, detail: str = "") -> None:
        self.calls.append(f"{method}:{detail}" if detail else method)
        if method in self.outages or f"{method}:{detail}" in self.outages:
            raise SejmApiUnavailableError(f"{method}: connection refused")

    def close(self) -> None:
        pass

    def list_votings(self, term: int, sitting: int) -> tuple[PlenaryVoting, ...]:
        self._called("list_votings", str(sitting))
        return self.sitting_votings.get(sitting, ())

    def list_terms(self) -> tuple[SejmTerm, ...]:
        self._called("list_terms")
        return tuple(self.terms)

    # Like the API, the fake answers per term: a process, print or /bills entry of another term
    # does not exist under this one (print numbers restart with every kadencja).

    def iter_processes(
        self, term: int, *, modified_since: datetime | None = None, document_type: str | None = None
    ) -> Iterator[ProcessSummary]:
        # `modified_since` is a server-side filter in the real client (`modifiedSince` on the
        # query), so what is written here stands in for the API and not for adapter code: it is
        # the API's behaviour recorded in `docs/roadmap.md`, and no test can prove it.
        self._called("iter_processes", str(term))
        for p in self.processes:
            if p.term != term:
                continue
            if modified_since is None or p.change_date >= modified_since:
                yield p

    def iter_bills(
        self, term: int, *, received_from: date | None = None
    ) -> Iterator[BillSubmission]:
        self._called("iter_bills", str(term))
        for sub in self.submissions:
            if sub.term != term:
                continue
            if received_from is None or sub.date_of_receipt >= received_from:
                yield sub

    def find_submission(self, term: int, print_number: str) -> BillSubmission | None:
        self._called("find_submission", print_number)
        return next(
            (s for s in self.submissions if s.term == term and s.print_number == print_number),
            None,
        )

    def find_process_by_rcl_num(
        self, term: int, rcl_num: str, *, since: date | None = None
    ) -> ProcessSummary | None:
        """The print an RCL project became — the one method of this gateway whose answer the real
        client works out itself rather than asking the API for, so the two are held to the same
        answer by `tests/unit/test_gateway_contract.py`: the number is normalised by the
        adapter's own `rcl_key`, and the window is the hand-over less a week, dated from the
        print or, failing that, from when the listing last changed."""
        self._called("find_process_by_rcl_num", rcl_num)
        wanted = rcl_key(rcl_num)
        if not wanted:  # or "" would equal the "" of every print that carries no number
            return None
        start = since - timedelta(days=7) if since is not None else None
        return next(
            (
                p
                for p in self.processes
                if p.term == term
                and rcl_key(p.rcl_num) == wanted
                and (start is None or (p.document_date or p.change_date.date()) >= start)
            ),
            None,
        )

    def get_process(self, term: int, number: str) -> ProcessDetail:
        self._called("get_process", number)
        detail = self.details.get(number)
        if detail is None or detail.term != term:
            raise RuntimeError(f"no process {number} in term {term}")
        return detail

    def get_print(self, term: int, number: str) -> PrintInfo:
        self._called("get_print", number)
        info = self.prints.get(number)
        if info is None or info.term != term:
            raise RuntimeError(f"no print {number} in term {term}")
        return info

    def self_amendments(self, term: int, number: str) -> tuple[PrintInfo, ...]:
        self._called("self_amendments", number)
        return tuple(
            sorted(
                (
                    info
                    for info in self.prints.values()
                    if info.term == term
                    and info.title.strip().casefold().startswith("autopoprawka")
                    and number in info.process_prints
                    and info.number != number
                ),
                key=lambda info: (info.document_date or date.min, info.number),
            )
        )

    def get_act(self, eli: str) -> ActInfo | None:
        self._called("get_act", eli)
        return self.acts.get(eli)

    def get_voting(self, term: int, sitting: int, number: int) -> tuple[Vote, ...]:
        self._called("get_voting", f"{sitting}/{number}")
        return self.votings[(sitting, number)]

    def get_committee(self, term: int, code: str) -> Committee:
        self._called("get_committee", code)
        return self.committees[code]

    def list_committee_sittings(self, term: int, code: str) -> tuple[CommitteeSitting, ...]:
        self._called("list_committee_sittings", code)
        if code not in self.committee_sittings:
            raise RuntimeError(f"no sittings for {code}")
        return self.committee_sittings[code]

    def list_sittings(self, term: int) -> tuple[SejmSitting, ...]:
        self._called("list_sittings")
        return tuple(s.model_copy(update={"agenda": ""}) for s in self.sittings)

    def get_sitting(self, term: int, number: int) -> SejmSitting:
        self._called("get_sitting", str(number))
        return next(s for s in self.sittings if s.number == number)

    def list_mps(self, term: int) -> tuple[Mp, ...]:
        self._called("list_mps")
        return self.mps

    def download(self, url: str, *, max_bytes: int | None = None) -> bytes:
        self._called("download", url)
        data = self.files[url]
        if max_bytes is not None and len(data) > max_bytes:
            raise AttachmentTooLargeError(url, max_bytes)
        return data


class FakeOrkaDownloader:
    """orka.sejm.gov.pl: the files of bills that have no print number yet.

    Serves them out of the gateway's own dictionary, because to a test they are all "the Sejm's
    files", and fails the way the real client does: `OrkaUnreachableError`, which is a per-bill
    problem and never ends a phase — a WAF can refuse one address and serve another.
    """

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.refuses: set[str] = set()  # URLs the WAF answers with its challenge page
        self.calls: list[str] = []

    def __call__(self, url: str, *, max_bytes: int | None = None) -> bytes:
        self.calls.append(url)
        if url in self.refuses:
            raise OrkaUnreachableError(
                f"GET {url}: HTTP 403", status_code=403
            )  # the WAF, judging our address
        if url not in self.files:
            raise OrkaUnreachableError(f"GET {url}: HTTP 404", status_code=404)
        data = self.files[url]
        if max_bytes is not None and len(data) > max_bytes:
            raise AttachmentTooLargeError(url, max_bytes)
        return data


class FakeTextExtractor:
    """Returns one fixed text for every file (or a text chosen by the file's bytes), or raises
    when told to."""

    def __init__(
        self,
        text: str = "Art. 1. Tekst ustawy. " * 50,
        *,
        error: Exception | None = None,
        by_content: dict[bytes, str] | None = None,
        page_count: int | None = None,
    ) -> None:
        self.text = text
        self.error = error
        self.by_content = by_content or {}
        self.page_count = page_count
        self.selections: list[tuple[int, int]] = []

    def extract(self, data: bytes) -> str:
        if self.error is not None:
            raise self.error
        return self.by_content.get(data, self.text)

    CHARS_PER_PAGE = MIN_CHARS_PER_PAGE * 7
    """What a page of a real print holds: the median over term 10 is ~2,200 characters.

    Written as a multiple of the threshold the analysis judges by, not as a bare 2,000, because
    the two have to stay on the same side of each other: a text this fake calls one page must
    read as a document and never as a scan. A test that wants the other side of the rule says
    so with `page_count`.
    """

    def pages(self, data: bytes) -> int:
        """As many pages as the text would really fill, unless the test says otherwise.

        The analysis tells a scan from a document by characters per page, so a fixture whose
        pages and text do not match would put every test on the wrong side of that rule.
        """
        if self.page_count is not None:
            return self.page_count
        return max(1, len(self.by_content.get(data, self.text)) // self.CHARS_PER_PAGE)

    def select_pages(self, data: bytes, *, first: int, count: int) -> bytes:
        """A shorter, distinct payload, the way a real selection is.

        Returning `data` itself would model the failure path: `PypdfTextExtractor.select_pages`
        hands back the original object when it cannot rewrite the file, and callers tell the two
        apart by identity — `TextLoader.first_pages` refuses to call a full file a window.
        """
        self.selections.append((first, count))
        pages = max(self.pages(data), 1)
        return data[: max(1, len(data) * min(count, pages) // pages)]


@dataclass
class FakeRclGateway:
    """`RclGateway` over dictionaries: the list rows, projects (timelines), stage catalogs, files
    and the RM-number redirects. Missing entries raise per-item errors."""

    listing: list[RclProjectSummary] = field(default_factory=list)
    projects: dict[int, RclProject] = field(default_factory=dict)  # timelines (no folders)
    stages: dict[int, RclStage] = field(default_factory=dict)  # by stage id, with folders
    files: dict[str, bytes] = field(default_factory=dict)
    rm_numbers: dict[str, int] = field(default_factory=dict)
    outages: set[str] = field(default_factory=set)
    calls: list[str] = field(default_factory=list)

    def close(self) -> None:
        pass

    def _called(self, method: str, detail: str = "") -> None:
        self.calls.append(f"{method}:{detail}" if detail else method)
        if method in self.outages:
            raise RclUnavailableError(f"{method}: request rejected")

    def list_projects(self, *, modified_since: date) -> Iterator[RclProjectSummary]:
        self._called("list_projects")
        # As on the live site: newest first, and a row without a date never stops the walk.
        rows = sorted(self.listing, key=lambda r: r.modified or date.max, reverse=True)
        for row in rows:
            if row.modified is None or row.modified >= modified_since:
                yield row

    def get_project(self, project_id: int) -> RclProject:
        """The project page: the timeline and nothing under it.

        Stripping the folders here is this fake standing in for the site's shape, not for
        `rcl_html`: what the page really carries is pinned by the saved pages in
        `tests/fixtures/rcl/` and read by `test_rcl_html.py`. Folders come one catalog at a time
        from `get_stage`, and a service that forgets to ask for them sees none — which is the
        whole point of answering this way.
        """
        self._called("get_project", str(project_id))
        project = self.projects[project_id]
        return project.model_copy(
            update={
                "stages": tuple(
                    st.model_copy(
                        update={"folders": (), "loose_documents": None, "catalog_read": False}
                    )
                    for st in project.stages
                ),
                "consultation": None,
            }
        )

    def get_stage(self, project_id: int, stage_id: int) -> RclStage:
        self._called("get_stage", f"{project_id}/{stage_id}")
        stage = self.stages[stage_id]
        return stage.model_copy(
            update={"catalog_read": True, "loose_documents": stage.loose_documents or ()}
        )

    def resolve_project_id(self, rm_number: str) -> int | None:
        self._called("resolve_project_id", rm_number)
        return self.rm_numbers.get(rm_number)

    def download(self, url: str, *, max_bytes: int | None = None) -> bytes:
        self._called("download", url)
        data = self.files[url]
        if max_bytes is not None and len(data) > max_bytes:
            raise AttachmentTooLargeError(url, max_bytes)
        return data

    def put(self, project: RclProject) -> None:
        """Make the fake RCL show this project (list row, timeline, catalogs)."""
        self.projects[project.id] = project
        for stage in project.stages:
            self.stages[stage.id] = stage
        row = RclProjectSummary(
            id=project.id,
            title=project.title,
            applicant=project.applicant,
            wykaz_number=project.wykaz_number,
            created=project.created,
            modified=project.modified,
        )
        self.listing = [r for r in self.listing if r.id != project.id] + [row]


@dataclass
class FakeWykazGateway:
    """`WykazGateway` over a list of entries: the register as one download."""

    entries_by_number: dict[str, WykazEntry] = field(default_factory=dict)
    outage: bool = False
    calls: int = 0

    def entries(self) -> tuple[WykazEntry, ...]:
        self.calls += 1
        if self.outage:
            raise WykazUnavailableError("gov.pl does not answer")
        return tuple(
            sorted(self.entries_by_number.values(), key=lambda e: e.published_at, reverse=True)
        )

    def find(self, number: str) -> WykazEntry | None:
        return self.entries_by_number.get(number)

    def close(self) -> None:
        pass

    def put(self, entry: WykazEntry) -> None:
        """Make the register show this entry."""
        self.entries_by_number[entry.number] = entry


@dataclass
class FakeSenateGateway:
    """`SenateGateway` over the acts the Senate lists, keyed by the Sejm's `titleFinal`."""

    acts: dict[str, SenateAct] = field(default_factory=dict)
    refused_urls: set[str] = field(default_factory=set)
    resolutions: dict[tuple[str, date], tuple[str, str]] = field(default_factory=dict)
    outage: bool = False
    calls: list[str] = field(default_factory=list)

    def find_act(self, title_final: str, *, passed_on: date) -> SenateAct | None:
        self.calls.append(f"find {title_final}")
        if self.outage:
            raise SenateUnavailableError("senat.gov.pl does not answer")
        act = self.acts.get(title_final)
        if act is None or act.received is None or act.received < passed_on:
            return None
        return act

    def read_act(self, url: str) -> SenateAct:
        self.calls.append(f"read {url}")
        if self.outage:
            raise SenateUnavailableError("senat.gov.pl does not answer")
        if url in self.refused_urls:
            raise SenateActRefusedError(f"GET {url}: HTTP 403")
        return next(a for a in self.acts.values() if a.url == url)

    def close(self) -> None:
        pass

    def amendment_resolution(self, number: str, adopted_on: date) -> tuple[str, str] | None:
        return self.resolutions.get((number, adopted_on))

    def put(self, title_final: str, act: SenateAct) -> None:
        """Make the Senate list this act, or show it as it now stands."""
        self.acts[title_final] = act


def make_amendments(**overrides: object) -> Amendments:
    fields: dict[str, object] = dict(
        summary="Сенат смягчил проект: срок подачи заявления продлён.",
        changes=["Срок подачи заявления продлён с 14 до 30 дней", "Убран сбор за дубликат"],
        affects_foreigners=True,
        confidence=0.85,
    )
    fields.update(overrides)
    return Amendments.model_validate(fields)


def make_digest(**overrides: object) -> DocumentDigest:
    fields: dict[str, object] = dict(
        summary="Правительство просит смягчить требования к сроку пребывания.",
        points=["Просит сохранить трёхлетний срок для выпускников польских вузов"],
        supports=True,
        affects_foreigners=True,
        confidence=0.8,
    )
    fields.update(overrides)
    return DocumentDigest.model_validate(fields)


def make_analysis(
    *, relevant: bool = True, score: int = 5, category: Category = Category.LEGAL_STAY
) -> Analysis:
    return Analysis(
        relevant=relevant,
        score=score,
        category=category,
        summary="Проект меняет правила легализации пребывания.",
        key_changes=["Изменение 1", "Изменение 2"],
        affected_groups=["держатели ВНЖ"],
        practical_impact="Нужно подать заявление раньше.",
        effective_date="через 14 дней после публикации",
        confidence=0.9,
        rationale="Меняет ustawa o cudzoziemcach.",
    )


def read_again(analysis: Analysis) -> Analysis:
    """A new text read against the old one: the model names what changed, as a real one does."""
    if analysis.names_changes:
        return analysis
    return analysis.model_copy(update={"changes_since_previous": ["Изменена статья 1."]})


def make_comparison(
    *, same_substance: bool = False, differences: list[str] | None = None
) -> JointComparison:
    return JointComparison(
        same_substance=same_substance,
        summary="Проект распространяет льготу и на студентов.",
        differences=differences if differences is not None else ["Срок 5 лет вместо 3"],
        confidence=0.8,
    )


def make_name(**overrides: object) -> BillName:
    fields: dict[str, object] = dict(
        name="Молчаливый ВНЖ",
        fallback="Ускоренный ВНЖ",
        basis="Решение о ВНЖ считается принятым, если орган молчит.",
    )
    fields.update(overrides)
    return BillName.model_validate(fields)


def joint_record(compared_with: list[str], comparison: JointComparison) -> JointRecord:
    return JointRecord(
        comparison=comparison,
        compared_with=compared_with,
        model="m",
        prompt_version=PROMPT_VERSION,
        created_at=datetime(2026, 9, 7, tzinfo=UTC),
    )


class FakeLlm:
    """Answers from a script keyed by bill number; an Exception in the script is raised."""

    TRIAGE_MODEL = "fake-triage"
    MODEL = "fake"
    TRIAGE_TOKENS = (10, 5)
    ANALYSIS_TOKENS = (100, 50)
    AMENDMENTS_TOKENS = (40, 20)
    SUPPLEMENT_TOKENS = (30, 15)
    JOINT_TOKENS = (20, 10)

    def __init__(
        self,
        script: dict[str, Analysis | Exception] | None = None,
        default: Analysis | None = None,
        triage_script: dict[str, Triage | Exception] | None = None,
        amendments_script: dict[str, Amendments | Exception] | None = None,
        supplement_script: dict[str, DocumentDigest | Exception] | None = None,
        joint_script: dict[str, JointComparison | Exception] | None = None,
    ) -> None:
        self.script = script or {}
        self.default = default or make_analysis()
        self.triage_script = triage_script or {}
        self.amendments_script = amendments_script or {}
        self.supplement_script = supplement_script or {}
        self.joint_script = joint_script or {}
        self.contexts: list[BillContext] = []
        self.triage_contexts: list[TriageContext] = []
        self.change_script: dict[str, ChangeReview | Exception] = {}
        self.change_contexts: list[ChangeContext] = []
        self.amendment_contexts: list[AmendmentsContext] = []
        self.supplement_contexts: list[SupplementContext] = []
        self.joint_contexts: list[JointContext] = []
        self.name_contexts: list[NameContext] = []
        self.counted: list[str] = []
        self.finds_no_changes = False
        self.count_fails = False
        self.count_overshoot = 1.0
        """How much worse than two characters to the token an already-cut text is counted as.

        What `_fit_to_budget` cuts to is scaled by the ratio the whole document measured, and
        `excerpts` keeps a different distribution — keyword-dense provisions, sometimes tables —
        so the trimmed text can count over the limit the whole one was scaled to fit. That is the
        guard's second refusal, and without a knob no test can reach it.
        """

    def triage(self, ctx: TriageContext) -> TriageRecord:
        self.triage_contexts.append(ctx)
        outcome = self.triage_script.get(
            ctx.number, Triage(affects_foreigners=True, confidence=0.9, rationale="касается")
        )
        if isinstance(outcome, Exception):
            raise outcome
        return TriageRecord(
            triage=outcome,
            model=self.TRIAGE_MODEL,
            prompt_version=PROMPT_VERSION,
            input_tokens=self.TRIAGE_TOKENS[0],
            output_tokens=self.TRIAGE_TOKENS[1],
        )

    def review_change(self, ctx: ChangeContext) -> ChangeReviewRecord:
        self.change_contexts.append(ctx)
        outcome = self.change_script.get(
            ctx.number, ChangeReview(material=True, confidence=0.9, rationale="меняет")
        )
        if isinstance(outcome, Exception):
            raise outcome
        return ChangeReviewRecord(
            review=outcome,
            model=self.TRIAGE_MODEL,
            prompt_version=PROMPT_VERSION,
            input_tokens=self.TRIAGE_TOKENS[0],
            output_tokens=self.TRIAGE_TOKENS[1],
        )

    def count_input_tokens(self, ctx: BillContext) -> int | None:
        """What the real tokenizer would say, near enough for a guard: Polish text runs about
        two characters to the token, a scanned page about 1600, and a text the guard has already
        cut runs `count_overshoot` times worse than the whole one it was cut from."""
        self.counted.append(ctx.number)
        if self.count_fails:
            return None
        pages = ctx.scan.pages if ctx.scan else 0
        rate = self.count_overshoot if ctx.truncated else 1.0
        return int(len(ctx.text) // 2 * rate) + pages * 1600

    def analyze(self, ctx: BillContext) -> AnalysisRecord:
        self.contexts.append(ctx)
        outcome = self.script.get(ctx.number, self.default)
        if isinstance(outcome, Exception):
            raise outcome
        if ctx.previous_summary is not None and not self.finds_no_changes:
            outcome = read_again(outcome)
        return AnalysisRecord(
            analysis=outcome,
            model=self.MODEL,
            prompt_version=PROMPT_VERSION,
            input_chars=len(ctx.text),
            truncated=ctx.truncated,
            text_source=ctx.text_source,
            created_at=datetime(2026, 9, 7, tzinfo=UTC),
            input_tokens=self.ANALYSIS_TOKENS[0],
            output_tokens=self.ANALYSIS_TOKENS[1],
        )

    def digest_supplement(self, ctx: SupplementContext) -> SupplementRecord:
        self.supplement_contexts.append(ctx)
        outcome = self.supplement_script.get(ctx.document_title, make_digest())
        if isinstance(outcome, Exception):
            raise outcome
        return SupplementRecord(
            number="",
            title=ctx.document_title,
            source_kind=ctx.source_kind,
            source_url="",
            digest=outcome,
            model=self.MODEL,
            prompt_version=PROMPT_VERSION,
            created_at=datetime(2026, 9, 7, tzinfo=UTC),
            input_tokens=self.SUPPLEMENT_TOKENS[0],
            output_tokens=self.SUPPLEMENT_TOKENS[1],
        )

    def compare_joint(self, ctx: JointContext) -> JointRecord:
        self.joint_contexts.append(ctx)
        outcome = self.joint_script.get(ctx.subject.number, make_comparison())
        if isinstance(outcome, Exception):
            raise outcome
        return JointRecord(
            comparison=outcome,
            compared_with=[other.number for other in ctx.others],
            model=self.MODEL,
            prompt_version=PROMPT_VERSION,
            created_at=datetime(2026, 9, 7, tzinfo=UTC),
            input_tokens=self.JOINT_TOKENS[0],
            output_tokens=self.JOINT_TOKENS[1],
        )

    def name_bill(self, ctx: NameContext) -> NameRecord:
        self.name_contexts.append(ctx)
        return NameRecord(
            proposal=make_name(),
            model=self.MODEL,
            prompt_version=PROMPT_VERSION,
            created_at=datetime(2026, 9, 7, tzinfo=UTC),
            input_tokens=self.JOINT_TOKENS[0],
            output_tokens=self.JOINT_TOKENS[1],
        )

    def summarize_amendments(self, ctx: AmendmentsContext) -> AmendmentsRecord:
        self.amendment_contexts.append(ctx)
        outcome = self.amendments_script.get(ctx.number, make_amendments())
        if isinstance(outcome, Exception):
            raise outcome
        return AmendmentsRecord(
            amendments=outcome,
            model=self.MODEL,
            prompt_version=PROMPT_VERSION,
            source_url="",
            source_kind=ctx.source_kind,
            created_at=datetime(2026, 9, 7, tzinfo=UTC),
            input_tokens=self.AMENDMENTS_TOKENS[0],
            output_tokens=self.AMENDMENTS_TOKENS[1],
        )


class FakeBatchBackend:
    """A batch that only answers once the test calls `resolve`: `submit` files it, `poll` says
    `"submitted"` until then, `fetch_results` raises if asked before `resolve`."""

    MODEL = "fake-batch"

    def __init__(
        self, script: dict[str, Analysis | Exception] | None = None, *, id_prefix: str = "batch"
    ) -> None:
        self.id_prefix = id_prefix
        self.script = script or {}
        self.secondary_script: dict[tuple[str, CallKind], BatchAnswer | Exception] = {}
        self.batches: dict[str, list[BatchRequest]] = {}
        self.resolved: set[str] = set()
        self.submitted: list[BatchRequest] = []
        self.forgotten: list[str] = []
        self.finds_no_changes = False

    def count_input_tokens(self, ctx: BillContext) -> int | None:
        return len(ctx.text) // 2 + 2_000

    def prepare_request(self, request: BatchRequest) -> BatchRequest:
        if request.payload_json is not None:
            return request.verify_payload()
        return request.freeze(
            payload_json=request.ctx.model_dump_json(),
            model=self.MODEL,
            prompt_version=PROMPT_VERSION,
            estimated_cost_usd=0.1,
        )

    def submit(self, requests: Sequence[BatchRequest]) -> str:
        batch_id = f"{self.id_prefix}-{len(self.batches) + 1}"
        self.batches[batch_id] = list(requests)
        self.submitted.extend(requests)
        return batch_id

    def poll(self, batch_id: str) -> BatchStatus:
        return "ended" if batch_id in self.resolved else "submitted"

    def fetch_results(self, batch_id: str, kind: CallKind = "analysis") -> Iterator[BatchResult]:
        assert batch_id in self.resolved, "fetch_results before resolve()"
        for req in self.batches[batch_id]:
            defaults: dict[CallKind, BatchAnswer] = {
                "analysis": make_analysis(),
                "reanalysis": make_analysis(),
                "explanation": make_analysis(),
                "amendments": make_amendments(),
                "supplement": make_digest(),
                "joint": make_comparison(),
                "name": make_name(),
                "commission_review": DocumentReview(
                    purpose="commission_review",
                    complete=False,
                    summary="",
                    consultation_findings=(),
                    effective_rules=(),
                    unresolved=("no scripted review",),
                ),
                "consultation_review": DocumentReview(
                    purpose="consultation_review",
                    complete=False,
                    summary="",
                    consultation_findings=(),
                    effective_rules=(),
                    unresolved=("no scripted review",),
                ),
                "act_application": DocumentReview(
                    purpose="act_application",
                    complete=False,
                    summary="",
                    consultation_findings=(),
                    effective_rules=(),
                    unresolved=("no scripted review",),
                ),
            }
            scripted = defaults[kind] if kind == "name" else self.script.get(req.number)
            outcome = self.secondary_script.get((req.number, kind), scripted or defaults[kind])
            if isinstance(outcome, Exception):
                yield BatchResult(
                    custom_id=req.custom_id,
                    error=str(outcome),
                    context_exceeded=isinstance(outcome, LlmContextExceededError),
                )
                continue
            if kind == "reanalysis" and isinstance(outcome, Analysis) and not self.finds_no_changes:
                outcome = read_again(outcome)
            yield BatchResult(
                custom_id=req.custom_id,
                answer=outcome,
                model=self.MODEL,
                prompt_version=PROMPT_VERSION,
                input_tokens=FakeLlm.ANALYSIS_TOKENS[0],
                output_tokens=FakeLlm.ANALYSIS_TOKENS[1],
            )

    def forget(self, batch_id: str) -> None:
        self.forgotten.append(batch_id)

    def resolve(self, batch_id: str | None = None) -> None:
        """Test-only: `batch_id`, or every batch filed so far, answers on the next poll/collect."""
        self.resolved.update([batch_id] if batch_id is not None else self.batches)


@dataclass
class FakePublishResult:
    message_id: int
    document_message_ids: list[int] = field(default_factory=list)


class FakePublisher(RenderingPublisher):
    """Records every post; message ids start at 101 and grow by one per post.

    It is the production publisher — `RenderingPublisher` renders every message kind once, and a
    concrete publisher only says how the result leaves — so what a test records is the message
    the channel would show, text included (`sent`, `edited`). The per-kind lists keep the domain
    objects the renderer does not carry (the print, the joint bill's primary, the day a reminder
    was rendered for).
    """

    def __init__(
        self,
        fail_on: set[str] | None = None,
        *,
        outage_on: set[str] | None = None,
        formatter: MessageFormatter | None = None,
        publication_by_id: Callable[[int], Publication | None] | None = None,
    ) -> None:
        super().__init__(formatter or MessageFormatter("ru"))
        self._publication_by_id = publication_by_id
        self.digest_send_attempts = 0
        self.continuation_attempts = 0
        self.fail_continuation_attempt: int | None = None
        self.unknown_continuation_attempt: int | None = None
        self.fail_digest_attempt: int | None = None
        self.unknown_digest_attempt: int | None = None
        self.sent: list[Outgoing] = []  # every message as rendered, in the order it went out
        self.edited: list[tuple[Outgoing, int]] = []
        self.new_bills: list[tuple[Bill, PrintInfo | None]] = []
        self.edits: list[tuple[Bill, int]] = []  # cards re-rendered in place (bill, message id)
        # "alternative bill" replies: (bill, the bill whose card it went under, reply_to)
        self.joint_bills: list[tuple[Bill, Bill, int | None]] = []
        self.updates: list[tuple[Bill, StatusChange, int | None]] = []
        self.update_roundups: list[str] = []
        self.acts: list[tuple[Bill, int | None]] = []
        self.in_force: list[tuple[Bill, int | None]] = []
        self.consultations: list[tuple[Bill, int | None, date]] = []
        self.consultation_results: list[tuple[Bill, int | None]] = []
        # one line per sitting told: (bill, the sitting, the card the line links to)
        self.agendas: list[tuple[Bill, AgendaItem, int | None]] = []
        self.sittings: list[tuple[SittingNews, ...]] = []  # each roundup post, line by line
        # retractions: (bill, the sitting taken back, whether it still meets)
        self.agenda_cancellations: list[tuple[Bill, AgendaItem, bool]] = []
        self.hearings: list[tuple[Bill, Stage, int | None, date]] = []
        self.fail_on = fail_on or set()  # bill numbers whose post fails (per-bill error)
        self.outage_on = outage_on or set()  # bill numbers whose post finds Telegram down
        # Telegram can answer a post and be gone by the time the card is edited.
        self.decision_deadlines: list[tuple[Bill, Phase, int | None, date]] = []
        self.outage_on_edit: set[str] = set()
        self.unknown_on_edit: set[str] = set()
        self._next_id = 100

    def _refuse(self, number: str) -> None:
        if number in self.outage_on:
            raise TelegramUnavailableError("sendMessage: ConnectError after 3 attempts")
        if number in self.fail_on:
            raise RuntimeError("telegram rejected the message")

    def _send(self, number: str) -> FakePublishResult:
        self._refuse(number)
        self._next_id += 1
        return FakePublishResult(message_id=self._next_id)

    def _deliver(self, message: Outgoing) -> FakePublishResult:
        if message.kind is PublicationKind.MESSAGE_PART:
            self.continuation_attempts += 1
            if self.continuation_attempts == self.fail_continuation_attempt:
                raise RuntimeError("continuation rejected")
            if self.continuation_attempts == self.unknown_continuation_attempt:
                raise DeliveryUncertainError("continuation timed out after send")
        if message.kind is PublicationKind.DIGEST:
            self.digest_send_attempts += 1
            if self.digest_send_attempts == self.fail_digest_attempt:
                raise RuntimeError("digest part rejected")
            if self.digest_send_attempts == self.unknown_digest_attempt:
                raise DeliveryUncertainError("digest part timed out after send")
        result = self._send(message.number)
        self.sent.append(message)
        return result

    def _edit(self, message: Outgoing, *, message_id: int) -> None:
        if message.number in self.outage_on_edit:
            raise TelegramUnavailableError("editMessageText: ConnectError after 3 attempts")
        if message.number in self.unknown_on_edit:
            raise DeliveryUncertainError("editMessageText: timed out after edit")
        self._send(message.number)
        self.edited.append((message, message_id))

    def texts(self, kind: PublicationKind) -> list[str]:
        """The text of every message of one kind, in the order the channel got it."""
        return [message.text for message in self.sent if message.kind is kind]

    def snapshot(self) -> dict[str, list[str]]:
        """Everything posted so far, as the channel would show it: kind -> bill numbers."""
        return {
            "new_bills": [b.number for b, _ in self.new_bills],
            "edits": [b.number for b, _ in self.edits],
            "joint_bills": [b.number for b, _, _ in self.joint_bills],
            "updates": [b.number for b, _, _ in self.updates],
            "acts": [b.number for b, _ in self.acts],
            "in_force": [b.number for b, _ in self.in_force],
            "consultations": [b.number for b, _, _ in self.consultations],
            "consultation_results": [b.number for b, _ in self.consultation_results],
            "decision_deadlines": [b.number for b, _, _, _ in self.decision_deadlines],
            "agendas": [b.number for b, _, _ in self.agendas],
            "agenda_cancellations": [b.number for b, _, _ in self.agenda_cancellations],
            "hearings": [b.number for b, _, _, _ in self.hearings],
        }

    def publish_new_bill(self, bill: Bill, print_info: PrintInfo | None) -> PublishResult:
        result = super().publish_new_bill(bill, print_info)
        self.new_bills.append((bill, print_info))
        return result

    def publish_prepared(self, publication: Publication) -> PublishResult:
        plan = publication.delivery
        assert plan is not None, "prepared delivery requires its saved payload"
        news: tuple[SittingNews, ...] = ()
        if plan.sitting_group and self._publication_by_id is not None:
            members = [self._publication_by_id(identity) for identity in plan.sitting_group]
            lines: list[SittingNews] = []
            for member in members:
                assert member is not None and member.delivery is not None, (
                    "sitting groups retain every member's saved payload"
                )
                lines.append(SittingNews.of(member.kind, member.delivery))
            news = tuple(lines)
            for line in news:
                self._refuse(line.bill.number)
        result = super().publish_prepared(publication)
        if news:
            self._record_sittings(news)
        if plan.edit_message_id is not None:
            if publication.kind is PublicationKind.MESSAGE_PART and plan.revision_of is not None:
                self.edits.append((Bill.model_validate_json(plan.bill_json), plan.edit_message_id))
            return result
        if not plan.rendered_text:
            return result
        if publication.kind in (PublicationKind.NEW_BILL, PublicationKind.JOINT_BILL):
            bill = Bill.model_validate_json(plan.bill_json)
            info = PrintInfo.model_validate_json(plan.print_json) if plan.print_json else None
            if publication.kind is PublicationKind.NEW_BILL:
                self.new_bills.append((bill, info))
            elif plan.primary_json:
                primary = Bill.model_validate_json(plan.primary_json)
                self.joint_bills.append((bill, primary, plan.reply_to))
        elif (
            publication.kind is PublicationKind.STATUS_UPDATE
            and not plan.update_group
            and not plan.sitting_group
        ):
            bill = Bill.model_validate_json(plan.bill_json)
            change = StatusChange.model_validate_json(plan.change_json)
            self.updates.append((bill, change, plan.reply_to))
        elif (
            publication.kind in (PublicationKind.AGENDA, PublicationKind.AGENDA_CANCELLED)
            and not plan.update_group
            and not plan.sitting_group
        ):
            self._record_sittings((SittingNews.of(publication.kind, plan),))
        elif (
            publication.kind
            in (
                PublicationKind.ACT_PUBLISHED,
                PublicationKind.CONSULTATION_RESULTS,
                PublicationKind.IN_FORCE,
                PublicationKind.CONSULTATION_DEADLINE,
                PublicationKind.DECISION_DEADLINE,
                PublicationKind.HEARING_DEADLINE,
            )
            and not plan.update_group
            and not plan.sitting_group
        ):
            bill = Bill.model_validate_json(plan.bill_json)
            if publication.kind is PublicationKind.ACT_PUBLISHED:
                self.acts.append((bill, plan.reply_to))
            elif publication.kind is PublicationKind.CONSULTATION_RESULTS:
                self.consultation_results.append((bill, plan.reply_to))
            elif publication.kind is PublicationKind.IN_FORCE:
                self.in_force.append((bill, plan.reply_to))
            else:
                assert plan.today is not None, "a prepared reminder saves the day it describes"
                if publication.kind is PublicationKind.CONSULTATION_DEADLINE:
                    self.consultations.append((bill, plan.reply_to, plan.today))
                elif publication.kind is PublicationKind.DECISION_DEADLINE:
                    assert plan.phase_json is not None, (
                        "a prepared decision reminder saves its phase"
                    )
                    phase = Phase.model_validate_json(plan.phase_json)
                    self.decision_deadlines.append((bill, phase, plan.reply_to, plan.today))
                else:
                    assert plan.hearing_json is not None, (
                        "a prepared hearing reminder saves its hearing"
                    )
                    hearing = Stage.model_validate_json(plan.hearing_json)
                    self.hearings.append((bill, hearing, plan.reply_to, plan.today))
        return result

    def edit_new_bill(self, bill: Bill, print_info: PrintInfo | None, *, message_id: int) -> None:
        super().edit_new_bill(bill, print_info, message_id=message_id)
        self.edits.append((bill, message_id))

    def publish_joint_bill(
        self, bill: Bill, primary: Bill, print_info: PrintInfo | None, reply_to: int | None
    ) -> PublishResult:
        result = super().publish_joint_bill(bill, primary, print_info, reply_to)
        self.joint_bills.append((bill, primary, reply_to))
        return result

    def publish_status_update(
        self, bill: Bill, change: StatusChange, reply_to: int | None, *, with_act: bool = False
    ) -> PublishResult:
        result = super().publish_status_update(bill, change, reply_to, with_act=with_act)
        self.updates.append((bill, change, reply_to))
        return result

    def publish_act_published(self, bill: Bill, reply_to: int | None) -> PublishResult:
        result = super().publish_act_published(bill, reply_to)
        self.acts.append((bill, reply_to))
        return result

    def publish_updates(self, text: str) -> PublishResult:
        result = super().publish_updates(text)
        self.update_roundups.append(text)
        return result

    def publish_in_force(
        self, bill: Bill, reply_to: int | None, *, today: date | None = None
    ) -> PublishResult:
        result = super().publish_in_force(bill, reply_to, today=today)
        self.in_force.append((bill, reply_to))
        return result

    def publish_consultation_deadline(
        self, bill: Bill, reply_to: int | None, *, today: date
    ) -> PublishResult:
        result = super().publish_consultation_deadline(bill, reply_to, today=today)
        self.consultations.append((bill, reply_to, today))
        return result

    def publish_consultation_results(self, bill: Bill, reply_to: int | None) -> PublishResult:
        result = super().publish_consultation_results(bill, reply_to)
        self.consultation_results.append((bill, reply_to))
        return result

    def publish_sittings(self, news: Sequence[SittingNews]) -> PublishResult:
        for line in news:
            self._refuse(line.bill.number)  # a failing bill fails the post it is a line of
        result = super().publish_sittings(news)
        self._record_sittings(news)
        return result

    def _record_sittings(self, news: Sequence[SittingNews]) -> None:
        self.sittings.append(tuple(news))
        for line in news:
            if line.cancelled:
                self.agenda_cancellations.append((line.bill, line.item, line.still_meets))
            else:
                self.agendas.append((line.bill, line.item, line.card_message_id))

    def publish_hearing_deadline(
        self, bill: Bill, hearing: Stage, reply_to: int | None, *, today: date
    ) -> PublishResult:
        result = super().publish_hearing_deadline(bill, hearing, reply_to, today=today)
        self.hearings.append((bill, hearing, reply_to, today))
        return result

    def publish_decision_deadline(
        self, bill: Bill, phase: Phase, reply_to: int | None, *, today: date
    ) -> PublishResult:
        result = super().publish_decision_deadline(bill, phase, reply_to, today=today)
        self.decision_deadlines.append((bill, phase, reply_to, today))
        return result


class FakeNotifier:
    def __init__(self) -> None:
        self.calls: list[tuple[RunReport, list[str]]] = []
        self.backfills: list[BackfillReport] = []

    def notify(self, report: RunReport, log_lines: list[str]) -> None:
        self.calls.append((report, log_lines))

    def notify_backfill(self, report: BackfillReport) -> None:
        self.backfills.append(report)


class FakeInbox:
    """Operator commands as the relay would file them; `put` adds one, `done` takes it out."""

    def __init__(self) -> None:
        self.commands: list[IncomingCommand] = []
        self.done_ids: list[int] = []
        self._next_id = 0

    def put(self, text: str, *, update_id: int | None = None) -> IncomingCommand:
        self._next_id += 1
        command = IncomingCommand(
            update_id=update_id if update_id is not None else self._next_id,
            chat_id="-1001",
            message_id=self._next_id + 500,
            text=text,
            received_at=datetime(2026, 9, 11, 8, 0, tzinfo=UTC),
        )
        self.commands.append(command)
        return command

    def pending(self) -> list[IncomingCommand]:
        return sorted(self.commands, key=lambda c: c.update_id)

    def done(self, command: IncomingCommand) -> None:
        self.done_ids.append(command.update_id)
        self.commands = [c for c in self.commands if c.update_id != command.update_id]


class FakeReplier:
    """Records the answer to every command; `outage` makes the channel unreachable, and
    `outage_after` lets it fall over in the middle of a phase (after N answers)."""

    def __init__(self, *, outage: bool = False, outage_after: int | None = None) -> None:
        self.replies: list[tuple[IncomingCommand, CommandOutcome]] = []
        self.outage = outage
        self.outage_after = outage_after

    def render(self, command: IncomingCommand, outcome: CommandOutcome) -> str | None:
        return outcome.rendered_reply

    def reply(self, command: IncomingCommand, outcome: CommandOutcome) -> None:
        if self.outage or (
            self.outage_after is not None and len(self.replies) >= self.outage_after
        ):
            raise TelegramUnavailableError("sendMessage: ConnectError after 3 attempts")
        self.replies.append((command, outcome))


class FakeUpdates:
    """Telegram's getUpdates over scripted batches: every call returns the next batch (an empty
    list when the script is exhausted) and records the offset it was asked for."""

    def __init__(self, *batches: list[ChannelPost], outage: bool = False) -> None:
        self.batches = list(batches)
        self.offsets: list[int | None] = []
        self.outage = outage

    def get_updates(self, *, offset: int | None, timeout: int) -> list[ChannelPost]:
        self.offsets.append(offset)
        if self.outage:
            raise TelegramUnavailableError("getUpdates: ConnectError after 3 attempts")
        return self.batches.pop(0) if self.batches else []


class FakeInboxWriter:
    def __init__(self, *, error: Exception | None = None) -> None:
        """`error` is raised for every command instead of filing it (or, for `/run`, instead of
        starting the workflow: in production both go through the one GitHub client)."""
        self.filed: list[IncomingCommand] = []
        self.error = error

    def put(self, command: IncomingCommand) -> None:
        if self.error is not None:
            raise self.error
        self.filed.append(command)


class FakeAcknowledger:
    def __init__(self) -> None:
        self.acknowledged: list[int] = []
        self.started_notes: list[str] = []
        self.presses: list[str] = []
        self.saved_ids: list[int] = []

    def queued(self, command: IncomingCommand) -> int:
        self.acknowledged.append(command.update_id)
        return 1000 + command.update_id

    def saved(self, command: IncomingCommand) -> None:
        self.saved_ids.append(command.update_id)

    def started(self, command: IncomingCommand, note: str, *, url: str | None = None) -> None:
        if command.acknowledgement_id is None:
            self.acknowledged.append(command.update_id)
        self.started_notes.append(note)

    def pressed(self, callback_id: str, text: str | None = None) -> None:
        self.presses.append(callback_id)


def button_press(update_id: int, text: str, *, chat_id: int = -1001) -> ChannelPost:
    """A pressed inline button as the relay sees it: the command it stands for, with a callback
    id to answer so the button stops spinning."""
    return channel_post(update_id, text, chat_id=chat_id).model_copy(
        update={"callback_id": f"cb{update_id}"}
    )


def channel_post(update_id: int, text: str | None, *, chat_id: int = -1001) -> ChannelPost:
    return ChannelPost(
        update_id=update_id,
        chat_id=chat_id,
        message_id=update_id + 500,
        text=text,
        date=datetime(2026, 9, 11, 8, 0, tzinfo=UTC),
    )
