"""The OpenAI adapter: request shape, record fields and error classification, on a stub client."""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx2 as httpx
import openai
import pytest
import tiktoken
from pydantic import BaseModel

from lexinform.adapters.llm_openai import LlmError, LlmFatalError, OpenAiAnalyzer
from lexinform.adapters.llm_prompts import (
    PROMPT_VERSION,
    build_user_prompt,
    change_review_system_prompt,
    gpt51_system_prompt,
    openai_system_prompt,
    triage_system_prompt,
)
from lexinform.errors import LlmContextExceededError
from lexinform.models import (
    Amendments,
    AmendmentsContext,
    Analysis,
    ApplicantType,
    BatchRequest,
    BillContext,
    ChangeContext,
    ChangedPassage,
    ChangeReview,
    DocumentDigest,
    JointBillDescription,
    JointComparison,
    JointContext,
    ScannedDocument,
    SupplementContext,
    Triage,
    TriageContext,
)
from lexinform.models.batch import AnalysisQuestion
from tests.fakes import make_amendments, make_analysis, make_comparison, make_digest


@dataclass
class _StubResponses:
    response: Any = None
    error: Exception | None = None
    calls: list[dict[str, Any]] = field(default_factory=list)

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.response


def _client(response: Any = None, *, error: Exception | None = None) -> Any:
    return SimpleNamespace(responses=_StubResponses(response=response, error=error))


def _message(text: str) -> Any:
    return SimpleNamespace(type="message", content=[SimpleNamespace(type="output_text", text=text)])


def _response(
    text: str, *, status: str = "completed", incomplete_reason: str | None = None, **usage: int
) -> Any:
    return SimpleNamespace(
        status=status,
        output=[_message(text)],
        incomplete_details=SimpleNamespace(reason=incomplete_reason) if incomplete_reason else None,
        usage=SimpleNamespace(
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
            input_tokens_details=SimpleNamespace(
                cached_tokens=usage.get("cached_tokens"),
                cache_write_tokens=usage.get("cache_write_tokens"),
            ),
        ),
    )


def _ctx(**overrides: Any) -> BillContext:
    fields: dict[str, Any] = dict(
        number="3039",
        title="Projekt",
        description="opis",
        document_date=None,
        applicant_type=ApplicantType.DEPUTIES,
        text="Art. 1.",
        truncated=False,
        text_source="pdf",
    )
    fields.update(overrides)
    return BillContext(**fields)


def _analyzer(client: Any, **kwargs: Any) -> OpenAiAnalyzer:
    return OpenAiAnalyzer(lambda: client, **kwargs)


def _prompt_of(call: dict[str, Any]) -> str:
    blocks = call["input"][1]["content"]
    return str(next(block["text"] for block in blocks if block["type"] == "input_text"))


def _files_of(call: dict[str, Any]) -> list[dict[str, Any]]:
    return [b for b in call["input"][1]["content"] if b["type"] == "input_file"]


def _api_error(cls: type[openai.APIStatusError], message: str) -> Exception:
    request = httpx.Request("POST", "https://api.test/v1/responses")
    response = httpx.Response(400, request=request)
    return cls(message, response=response, body=None)


def test_analysis_request_uses_the_gpt51_prompt_and_records_usage() -> None:
    client = _client(
        _response(make_analysis().model_dump_json(), input_tokens=1200, output_tokens=300)
    )
    analyzer = _analyzer(
        client,
        model="gpt-5.1",
        output_language="ru",
        effort="medium",
        clock=lambda: datetime(2026, 9, 22, tzinfo=UTC),
    )

    record = analyzer.analyze(_ctx())

    call = client.responses.calls[0]
    assert call["model"] == "gpt-5.1"
    assert call["prompt_cache_retention"] == "24h"
    assert call["reasoning"] == {"effort": "medium"}
    assert call["text"]["format"]["strict"] is True
    assert call["input"][0] == {"role": "system", "content": gpt51_system_prompt("ru")}
    assert "Druk nr 3039" in _prompt_of(call) and _files_of(call) == []
    assert record.model == "gpt-5.1" and record.prompt_version == PROMPT_VERSION
    assert (record.input_tokens, record.output_tokens, record.cache_creation_input_tokens) == (
        1200,
        300,
        0,
    )


@pytest.mark.parametrize("scanned", [False, True])
def test_triage_uses_structured_output_for_excerpts_and_scan_windows(scanned: bool) -> None:
    scan = ScannedDocument(data="JVBERi0=", pages=8, of_pages=14, sha256="abc") if scanned else None
    ctx = TriageContext(
        number="3039",
        title="Projekt",
        description=None,
        applicant_type=ApplicantType.DEPUTIES,
        excerpts="Art. 1. Zezwolenie na pobyt." if scan is None else "",
        text_chars=26_000 if scan is None else 0,
        scan=scan,
    )
    answer = Triage(affects_foreigners=False, confidence=0.7, rationale="Мало данных.")
    client = _client(
        _response(
            answer.model_dump_json(),
            input_tokens=9_000,
            output_tokens=400,
            cached_tokens=1_000,
            cache_write_tokens=2_000,
        )
    )

    record = _analyzer(client, model="gpt-6.1-sol").triage(ctx)

    call = client.responses.calls[0]
    assert call["model"] == "gpt-6.1-sol"
    assert call["reasoning"] == {"effort": "medium"}
    assert call["input"][0]["content"][0]["text"] == triage_system_prompt("ru")
    output_format = call["text"]["format"]
    assert output_format["name"] == "triage" and output_format["strict"] is True
    assert set(output_format["schema"]["required"]) == {
        "affects_foreigners",
        "confidence",
        "rationale",
    }
    assert output_format["schema"]["additionalProperties"] is False
    if scan is None:
        assert _files_of(call) == []
        assert ctx.excerpts in _prompt_of(call)
    else:
        assert _files_of(call)[0]["file_data"] == "data:application/pdf;base64,JVBERi0="
        assert "8 z 14" in _prompt_of(call)
    assert record.triage == answer and not record.rejects(min_confidence=0.8)
    assert record.model == "gpt-6.1-sol" and record.prompt_version == PROMPT_VERSION
    assert (record.input_tokens, record.output_tokens) == (6_000, 400)
    assert (record.cache_read_input_tokens, record.cache_creation_input_tokens) == (1_000, 2_000)


def test_change_review_sends_the_diff_and_returns_the_materiality_decision() -> None:
    ctx = ChangeContext(
        number="3039",
        title="Projekt",
        summary="Срок подачи заявления.",
        key_changes=[],
        passages=[ChangedPassage(old="30 dni", new="60 dni", before="termin ", after=".")],
        changed_words=1,
        total_words=50,
    )
    answer = ChangeReview(material=True, confidence=0.95, rationale="Срок увеличен до 60 дней.")
    response = _response(answer.model_dump_json(), input_tokens=600, output_tokens=250)
    response.output[0].phase = "final_answer"
    update = _message("Сравниваю сроки.")
    update.phase = "commentary"
    response.output.insert(0, update)
    client = _client(response)

    record = _analyzer(client, model="gpt-6.1-sol", output_language="en").review_change(ctx)

    call = client.responses.calls[0]
    assert call["model"] == record.model == "gpt-6.1-sol"
    assert call["input"][0]["content"][0]["text"] == change_review_system_prompt("en")
    assert "BYŁO: 30 dni\nJEST: 60 dni" in _prompt_of(call)
    assert _files_of(call) == []
    assert call["text"]["format"]["name"] == "change_review"
    assert record.review == answer and not record.settles(min_confidence=0.8)
    assert (record.input_tokens, record.output_tokens) == (600, 250)


def test_missing_openai_credentials_are_a_systemic_triage_error() -> None:
    def missing_credentials() -> openai.OpenAI:
        raise openai.OpenAIError("Missing credentials")

    analyzer = OpenAiAnalyzer(missing_credentials, model="gpt-6.1-sol")
    ctx = TriageContext(
        number="3039",
        title="Projekt",
        description=None,
        applicant_type=ApplicantType.DEPUTIES,
        excerpts="Art. 1.",
        text_chars=26_000,
    )

    with pytest.raises(LlmFatalError, match="Missing credentials"):
        analyzer.triage(ctx)


def test_cached_input_is_not_counted_again_as_uncached_input() -> None:
    client = _client(
        _response(
            make_analysis().model_dump_json(),
            input_tokens=1200,
            cached_tokens=1000,
            output_tokens=300,
        )
    )

    record = _analyzer(client).analyze(_ctx())

    assert record.input_tokens == 200
    assert record.cache_read_input_tokens == 1000
    assert record.cache_creation_input_tokens == 0


def test_cache_key_is_shared_across_bills_with_the_same_instructions() -> None:
    client = _client(_response(make_analysis().model_dump_json()))
    analyzer = _analyzer(client)

    analyzer.analyze(_ctx(number="1039", text="first bill"))
    analyzer.analyze(_ctx(number="1040", text="second bill"))

    first, second = client.responses.calls
    assert first["prompt_cache_key"] == second["prompt_cache_key"]
    assert first["prompt_cache_retention"] == second["prompt_cache_retention"] == "24h"


def test_sol_caches_only_the_system_prompt_and_records_the_write() -> None:
    client = _client(
        _response(
            make_analysis().model_dump_json(),
            input_tokens=1600,
            cache_write_tokens=1456,
            output_tokens=300,
        )
    )

    record = _analyzer(client, model="gpt-6.1-sol").analyze(_ctx())

    call = client.responses.calls[0]
    assert call["prompt_cache_options"] == {"mode": "explicit"}
    assert "prompt_cache_retention" not in call
    assert call["input"][0] == {
        "role": "system",
        "content": [
            {
                "type": "input_text",
                "text": openai_system_prompt("gpt-6.1-sol", "ru"),
                "prompt_cache_breakpoint": {"mode": "explicit"},
            }
        ],
    }
    assert (record.input_tokens, record.cache_creation_input_tokens) == (144, 1456)


def test_the_sol_batch_request_caches_only_the_system_prompt() -> None:
    request = BatchRequest(
        custom_id="sol",
        term=10,
        number="3039",
        question=AnalysisQuestion(kind="analysis", ctx=_ctx()),
    )

    prepared = _analyzer(_client(), model="gpt-6.1-sol").prepare_request(request)

    assert prepared.payload_json is not None, "prepare_request always fills the payload"
    body = json.loads(prepared.payload_json)["body"]
    assert body["prompt_cache_options"] == {"mode": "explicit"}
    assert body["input"][0]["content"][0]["prompt_cache_breakpoint"] == {"mode": "explicit"}
    assert "score is always an integer from 1 to 5" in body["input"][0]["content"][0]["text"]


def test_sol_input_is_counted_on_o200k_base() -> None:
    encoding = tiktoken.get_encoding("o200k_base")
    system, prompt = openai_system_prompt("gpt-6.1-sol", "ru"), build_user_prompt(_ctx())

    tokens = _analyzer(_client(), model="gpt-6.1-sol").count_input_tokens(_ctx())

    assert tokens == len(encoding.encode(system)) + len(encoding.encode(prompt))


def test_effort_none_omits_the_reasoning_param() -> None:
    client = _client(_response(make_analysis().model_dump_json()))
    _analyzer(client, effort="none").analyze(_ctx())

    assert client.responses.calls[0]["reasoning"] is None


def test_a_scanned_print_is_sent_as_an_input_file_before_the_prompt() -> None:
    client = _client(_response(make_analysis().model_dump_json(), input_tokens=16_000))
    scan = ScannedDocument(data="JVBERi0=", pages=9, of_pages=10, sha256="abc")

    _analyzer(client).analyze(_ctx(text="", text_source="scan", scan=scan))

    files = _files_of(client.responses.calls[0])
    assert files == [
        {
            "type": "input_file",
            "filename": "document.pdf",
            "file_data": "data:application/pdf;base64,JVBERi0=",
        }
    ]


def test_a_refusal_output_item_is_a_per_bill_error() -> None:
    response = SimpleNamespace(
        status="completed",
        output=[SimpleNamespace(type="refusal", content=[])],
        incomplete_details=None,
    )
    with pytest.raises(LlmError, match="refused"):
        _analyzer(_client(response)).analyze(_ctx())


def test_an_incomplete_response_is_a_per_bill_error() -> None:
    response = _response(
        make_analysis().model_dump_json(),
        status="incomplete",
        incomplete_reason="max_output_tokens",
    )
    with pytest.raises(LlmError, match="max_output_tokens"):
        _analyzer(_client(response)).analyze(_ctx())


def test_unparsable_output_is_a_per_bill_error() -> None:
    response = SimpleNamespace(status="completed", output=[], incomplete_details=None)
    with pytest.raises(LlmError, match="no parsable"):
        _analyzer(_client(response)).analyze(_ctx())


@pytest.mark.parametrize(
    "error",
    [
        _api_error(openai.NotFoundError, "model: x"),  # unknown model id
        _api_error(openai.AuthenticationError, "invalid api key"),
    ],
)
def test_configuration_problems_are_fatal(error: Exception) -> None:
    with pytest.raises(LlmFatalError):
        _analyzer(_client(error=error)).analyze(_ctx())


@pytest.mark.parametrize(
    "message",
    [
        "input is too long for this model",
        "context_length_exceeded",
        "Input tokens exceed the configured limit of 272,000 tokens",
    ],
)
def test_oversized_input_is_a_context_error(message: str) -> None:
    error = _api_error(openai.BadRequestError, message)
    with pytest.raises(LlmContextExceededError):
        _analyzer(_client(error=error)).analyze(_ctx())


def test_the_client_is_built_lazily_and_only_once() -> None:
    """The openai SDK validates credentials at construction; building it for every command that
    merely wires the container — never mind one that never calls the model — would demand a key
    nothing here needs."""
    built = []

    def factory() -> Any:
        built.append(1)
        return _client(_response(make_analysis().model_dump_json()))

    analyzer = OpenAiAnalyzer(factory)
    assert built == []

    analyzer.analyze(_ctx())
    analyzer.analyze(_ctx())
    assert built == [1]


def test_count_input_tokens_is_a_local_estimate_not_a_call() -> None:
    client = _client()
    analyzer = _analyzer(client)

    tokens = analyzer.count_input_tokens(_ctx())

    assert tokens is not None and tokens > 0
    assert client.responses.calls == []


def test_count_input_tokens_is_none_for_a_scan() -> None:
    analyzer = _analyzer(_client())
    scan = ScannedDocument(data="JVBERi0=", pages=1, of_pages=1, sha256="abc")

    assert analyzer.count_input_tokens(_ctx(text="", text_source="scan", scan=scan)) is None


def test_amendments_request_uses_the_amendments_prompt() -> None:
    client = _client(_response(make_amendments().model_dump_json(), input_tokens=800))
    ctx = AmendmentsContext(
        number="3039",
        title="Projekt",
        source_kind="senate_amendments",
        text="Poprawka 1. W art. 5 ...",
        truncated=False,
        previous_summary="Проект меняет правила.",
        previous_key_changes=["Изменение 1"],
    )

    record = _analyzer(client, output_language="ru").summarize_amendments(ctx)

    call = client.responses.calls[0]
    assert call["text"]["format"]["name"] == "amendments"
    assert "amendments" in call["input"][0]["content"]
    prompt = _prompt_of(call)
    assert "uchwała Senatu z poprawkami" in prompt and "Проект меняет правила." in prompt
    assert record.source_kind == "senate_amendments" and record.input_tokens == 800


def test_supplement_request_carries_a_scan_when_the_filing_is_one() -> None:
    client = _client(_response(make_digest().model_dump_json()))
    scan = ScannedDocument(data="JVBERi0=", pages=2, of_pages=2, sha256="abc")
    ctx = SupplementContext(
        number="3039",
        title="Projekt",
        document_title="Stanowisko Rządu",
        source_kind="government_position",
        text="",
        truncated=False,
        scan=scan,
        previous_summary="Опис.",
    )

    record = _analyzer(client).digest_supplement(ctx)

    assert _files_of(client.responses.calls[0]) != []
    assert record.title == "Stanowisko Rządu"


def test_joint_comparison_request_compares_the_descriptions_not_the_texts() -> None:
    client = _client(_response(make_comparison().model_dump_json()))
    ctx = JointContext(
        subject=JointBillDescription(
            number="1933", title="A", applicant_type=ApplicantType.DEPUTIES, summary="Опис A."
        ),
        others=[
            JointBillDescription(
                number="1929",
                title="B",
                applicant_type=ApplicantType.GOVERNMENT,
                summary="Опис B.",
            )
        ],
    )

    record = _analyzer(client).compare_joint(ctx)

    prompt = _prompt_of(client.responses.calls[0])
    assert "druk nr 1933" in prompt.lower() and "druk nr 1929" in prompt.lower()
    assert record.compared_with == ["1929"]


def _shape(prop: dict[str, Any], defs: dict[str, Any]) -> dict[str, Any]:
    """A property reduced to what strict Structured Outputs enforces: its types, enum and items."""
    if "$ref" in prop:
        prop = defs[prop["$ref"].rsplit("/", 1)[-1]]
    if "anyOf" in prop:
        variants = [_shape(variant, defs) for variant in prop["anyOf"]]
        merged: dict[str, Any] = {"types": sorted(t for v in variants for t in v["types"])}
        for key in ("enum", "items", "properties"):
            merged[key] = next((v[key] for v in variants if v[key] is not None), None)
        return merged
    kind = prop["type"]
    return {
        "types": sorted(kind if isinstance(kind, list) else [kind]),
        "enum": sorted(prop["enum"]) if "enum" in prop else None,
        "items": _shape(prop["items"], defs) if "items" in prop else None,
        "properties": (
            {name: _shape(sub, defs) for name, sub in prop["properties"].items()}
            if "properties" in prop
            else None
        ),
    }


def _shapes(schema: dict[str, Any]) -> dict[str, dict[str, Any]]:
    defs = schema.get("$defs", {})
    return {name: _shape(prop, defs) for name, prop in schema["properties"].items()}


def _sent_schemas() -> dict[type[BaseModel], dict[str, Any]]:
    """The schema each of the four calls actually sends, keyed by the model that parses it."""
    calls: list[tuple[type[BaseModel], BaseModel, Callable[[OpenAiAnalyzer], object]]] = [
        (Analysis, make_analysis(), lambda a: a.analyze(_ctx())),
        (
            Amendments,
            make_amendments(),
            lambda a: a.summarize_amendments(
                AmendmentsContext(
                    number="3039",
                    title="Projekt",
                    source_kind="senate_amendments",
                    text="Poprawka 1.",
                    truncated=False,
                    previous_summary="Опис.",
                )
            ),
        ),
        (
            DocumentDigest,
            make_digest(),
            lambda a: a.digest_supplement(
                SupplementContext(
                    number="3039",
                    title="Projekt",
                    document_title="Stanowisko Rządu",
                    source_kind="government_position",
                    text="Tekst.",
                    truncated=False,
                    previous_summary="Опис.",
                )
            ),
        ),
        (
            JointComparison,
            make_comparison(),
            lambda a: a.compare_joint(
                JointContext(
                    subject=JointBillDescription(
                        number="1933",
                        title="A",
                        applicant_type=ApplicantType.DEPUTIES,
                        summary="Опис.",
                    ),
                    others=[],
                )
            ),
        ),
    ]
    sent: dict[type[BaseModel], dict[str, Any]] = {}
    for model, answer, call in calls:
        client = _client(_response(answer.model_dump_json()))
        call(_analyzer(client))
        sent[model] = client.responses.calls[0]["text"]["format"]["schema"]
    return sent


@pytest.mark.parametrize("model", [Analysis, Amendments, DocumentDigest, JointComparison])
def test_the_hand_written_schema_matches_the_pydantic_model(model: type[BaseModel]) -> None:
    schema = _sent_schemas()[model]

    assert _shapes(schema) == _shapes(model.model_json_schema())
    assert sorted(schema["required"]) == sorted(model.model_fields)
    assert schema["additionalProperties"] is False


def test_the_batch_request_sends_the_same_analysis_schema_as_the_synchronous_call() -> None:
    request = BatchRequest(
        custom_id="parity",
        term=10,
        number="3039",
        question=AnalysisQuestion(kind="analysis", ctx=_ctx()),
    )

    prepared = _analyzer(_client()).prepare_request(request)

    assert prepared.payload_json is not None, "prepare_request always fills the payload"
    body = json.loads(prepared.payload_json)["body"]
    assert body["text"]["format"]["schema"] == _sent_schemas()[Analysis]
