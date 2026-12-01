"""The research Agent runs against SDK-level HTTP mocks, never live APIs."""

import asyncio
import json

import httpx2
import pytest
from openai import AsyncOpenAI
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.profiles.openai import OpenAIModelProfile
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.usage import RunUsage
from test_real_planner import configured

from tripweave.domain import Requirements
from tripweave.planning_contracts import ResearchFact
from tripweave.planning_research import research_missing_information
from tripweave.research_evidence import (
    carry_research_fact,
    numbered_source,
    usable_research_fact,
    validate_evidence,
)

QUOTE = "2026-11-21开放时间09:00至17:00，16:00停止入场。"
PLACES = {
    "p0": {"id": "p0", "name": "测试馆人民广场馆", "address": "测试地址"},
    "p1": {"id": "p1", "name": "另一处测试馆", "address": "另一区"},
}


def need(**changes):
    return {
        "place_id": "p0",
        "day": 1,
        "fields": ["opening_hours"],
        "question": "当天何时开放？",
        **changes,
    }


def citation(source_id=1, paragraph_ids=(1,)):
    return {"source_id": source_id, "paragraph_ids": list(paragraph_ids)}


def fact(**changes):
    return {
        "place_id": "p0",
        "day": 1,
        "field": "opening_hours",
        "status": "found",
        "date_scope": {"basis": "recurring", "detail": "普通散客的常规参观规则适用于本次日期。"},
        "value": "09:00至17:00开放。",
        "citations": [citation()],
        "windows": [{"day": 1, "start_time": "09:00", "end_time": "17:00"}],
        **changes,
    }


def completion(calls):
    return httpx2.Response(
        200,
        json={
            "id": "research-completion",
            "object": "chat.completion",
            "created": 1,
            "model": "deepseek-flash",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": f"research-{i}",
                                "type": "function",
                                "function": {"name": name, "arguments": json.dumps(args)},
                            }
                            for i, (name, args) in enumerate(calls)
                        ],
                    },
                }
            ],
            "usage": {"prompt_tokens": 42, "completion_tokens": 20, "total_tokens": 62},
        },
    )


def final(body, facts):
    tool = next(
        tool["function"]["name"]
        for tool in body["tools"]
        if tool["function"]["name"] != "search_place_information"
    )
    return completion([(tool, {"facts": facts})])


def search_plan_args(body):
    """Provide model-authored query strings for each assigned research task."""
    context = json.loads(body["messages"][-1]["content"])
    assert context["task"] == "plan_searches"
    queries = []
    for task in context["tasks"]:
        assert "sources" not in task
        prefix = f"{task['date']} {task['name'][:60]}"
        queries.append(
            {
                "place_id": task["place_id"],
                "day": task["day"],
                "query": f"{prefix} 参观规则",
                "fallback_query": f"{prefix} 官方参观须知",
            }
        )
    return {"queries": queries}


def sources(quote=QUOTE):
    return httpx2.Response(
        200,
        json={
            "results": [
                {
                    "url": "https://museum.example/visit",
                    "title": "指定日期参观说明",
                    "summary": quote,
                }
            ]
        },
    )


async def run_research(
    provider,
    needs=None,
    *,
    settings=None,
    usage=None,
    on_progress=None,
    visit_date="2026-11-21",
    **research_options,
):
    settings = settings or configured()
    usage = usage or RunUsage()
    trace = []
    transport = httpx2.MockTransport(provider)
    async with AsyncOpenAI(
        api_key="sdk-test-key",
        base_url="https://api.deepseek.com",
        http_client=httpx2.AsyncClient(transport=transport),
        max_retries=0,
    ) as sdk:
        model = OpenAIChatModel(
            settings.model,
            provider=OpenAIProvider(openai_client=sdk),
            profile=OpenAIModelProfile(
                openai_supports_strict_tool_definition=False, supports_forced_tool_choice=False
            ),
        )
        result = await research_missing_information(
            model,
            needs or [need()],
            Requirements(date=visit_date, days=2, notes="PRIVATE-NOTES-DO-NOT-SEARCH"),
            PLACES,
            settings,
            usage,
            trace,
            transport=transport,
            on_progress=on_progress,
            **research_options,
        )
    return result, usage, trace


async def test_archived_summary_reads_the_selected_document_and_reuses_saved_body():
    url = "https://museum.example/holiday"
    summary = {
        "place_id": "p0",
        "day": 1,
        "date": "2026-11-21",
        "kind": "search",
        "queried_at": "fixture-time",
        "sources": [numbered_source({"id": 1, "title": "假日公告", "url": url, "excerpt": "摘要"})],
    }
    calls = []

    def provider(request):
        calls.append(request.url.path)
        body = json.loads(request.content)
        if request.url.path.endswith("/tools/fetch"):
            assert body["url"] == url
            return httpx2.Response(200, json={"title": "假日公告", "content": QUOTE})
        assert request.url.path.endswith("/chat/completions")
        task = json.loads(body["messages"][-1]["content"])["tasks"][0]
        assert task["sources"][0]["paragraphs"][0]["text"] == QUOTE
        return final(body, [fact()])

    needs = [need(source_url=url)]
    result, usage, _ = await run_research(
        provider,
        needs,
        prefetch=True,
        archive=[summary],
        search_attempts={("p0", 1, "opening_hours"): 2},
    )
    assert result["outcome"] == "complete" and usage.requests == 1
    assert sum(path.endswith("/fetch") for path in calls) == 1
    assert result["search_calls"] == 0
    assert result["source_snapshots"][0]["kind"] == "fetch"
    calls.clear()
    reused, usage, _ = await run_research(
        provider,
        needs,
        prefetch=True,
        archive=[summary, *result["source_snapshots"]],
    )
    assert reused["facts"][0]["citations"][0]["url"] == url
    assert len(calls) == usage.requests == 1
    assert reused["source_snapshots"] == []


async def test_found_facts_bind_citations_and_parallel_repeated_search_reuses_one_request():
    model_calls, search_calls = [], []

    async def provider(request):
        body = json.loads(request.content)
        if request.url.path.endswith("/tools/search"):
            search_calls.append(body)
            # The two tool calls run concurrently, so a plain completed-result cache is insufficient.
            await asyncio.sleep(0.01)
            return sources()
        model_calls.append(body)
        if len(model_calls) == 1:
            return completion([("search_place_information", {"place_id": "p0", "day": 1})] * 2)
        return final(
            body,
            [
                fact(),
                fact(
                    field="last_admission",
                    value="16:00停止入场。",
                    windows=[],
                    last_admission="16:00",
                ),
            ],
        )

    shared = RunUsage(requests=1, input_tokens=10, output_tokens=1)
    result, usage, trace = await run_research(
        provider, [need(fields=["opening_hours", "last_admission"])], usage=shared
    )
    assert result["outcome"] == "complete" and not result["issues"]
    assert result["search_calls"] == len(search_calls) == 1
    assert usage is shared and usage.requests == 3 and usage.input_tokens == 94
    assert all(item["evidence_status"] == "web_reported" for item in result["facts"])
    source = {"title": "指定日期参观说明", "url": "https://museum.example/visit"}
    saved = result["facts"][0]
    assert saved["sources"] == [source]
    assert saved["citations"] == [
        {"source_id": 1, **source, "paragraphs": [{"id": 1, "text": QUOTE}]}
    ]
    assert saved["quote"] == QUOTE and carry_research_fact(saved) == saved
    assert result["facts"][0]["date"] == "2026-11-21"
    assert result["facts"][0]["queried_at"]
    assert result["facts"][1]["last_admission"] == "16:00"
    assert "2026-11-21" in search_calls[0]["query"]
    assert "测试馆人民广场馆" in search_calls[0]["query"]
    assert search_calls[0]["ori_question"] == "当天何时开放？"
    assert "PRIVATE-NOTES" not in json.dumps(search_calls)
    assert json.loads(model_calls[0]["messages"][-1]["content"])["tasks"][0]["fields"] == [
        "opening_hours",
        "last_admission",
    ]
    tool_sources = [
        json.loads(message["content"])["sources"]
        for message in model_calls[1]["messages"]
        if message["role"] == "tool"
    ]
    assert tool_sources and tool_sources[0] == [
        {"id": 1, **source, "paragraphs": [{"id": 1, "text": QUOTE}]}
    ]
    assert trace[-1]["event"] == "research_complete"
    assert [event for event in trace if event["event"] == "research_search_attempt"] == [
        {
            "event": "research_search_attempt",
            "place_id": "p0",
            "day": 1,
            "fields": ["opening_hours", "last_admission"],
            "question_attached": True,
            "query_origin": "template",
        }
    ]


@pytest.mark.parametrize(
    "changed,code",
    [
        ({"citations": [citation(source_id=2)]}, "source_id_invalid"),
        ({"citations": [citation(paragraph_ids=(2,))]}, "paragraph_id_invalid"),
        ({"windows": []}, "opening_structure_missing"),
    ],
)
async def test_unbound_citations_or_incomplete_timing_never_complete_a_critical_time_gap(
    changed, code
):
    calls = []

    def provider(request):
        if request.url.path.endswith("/tools/search"):
            return sources()
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            return completion([("search_place_information", {"place_id": "p0", "day": 1})])
        return final(body, [fact(**changed)])

    result, _, _ = await run_research(provider)
    assert result["outcome"] == "needs_information"
    assert result["issues"][0]["missing_fields"] == ["opening_hours"]
    assert not result["facts"][0]["windows"]
    assert any(item["code"] == code and not item["resolved"] for item in result["diagnostics"])
    if "citations" in changed:
        assert result["facts"][0]["status"] == "unknown"
        assert result["facts"][0]["sources"] == []
    else:
        assert result["facts"][0]["status"] == "found"
        assert result["facts"][0]["evidence_status"] == "web_reported"


@pytest.mark.parametrize("report_mode", ["missing", "duplicate", "unrequested", "no_search"])
async def test_missing_conflicting_or_unsourced_report_cannot_inject_a_fact(report_mode):
    calls = []

    def provider(request):
        if request.url.path.endswith("/tools/search"):
            return sources()
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1 and report_mode != "no_search":
            return completion([("search_place_information", {"place_id": "p0", "day": 1})])
        reports = {
            "missing": [],
            "duplicate": [
                fact(),
                {"place_id": "p0", "day": 1, "field": "opening_hours", "status": "unknown"},
            ],
            "unrequested": [fact(place_id="p1")],
            "no_search": [fact()],
        }
        return final(body, reports[report_mode])

    result, _, _ = await run_research(provider)
    assert result["outcome"] == "needs_information"
    assert len(result["facts"]) == 1
    assert result["facts"][0]["place_id"] == "p0"
    assert result["facts"][0]["status"] == "unknown"


async def test_paragraph_ids_are_scoped_to_each_place_and_day():
    calls = []

    def provider(request):
        if request.url.path.endswith("/tools/search"):
            query = json.loads(request.content)["query"]
            return sources(
                "另馆的资料只有一段。" if "另一处测试馆" in query else "本馆参观信息。\n\n" + QUOTE
            )
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            return completion(
                [("search_place_information", {"place_id": pid, "day": 1}) for pid in ("p0", "p1")]
            )
        return final(
            body,
            [
                fact(citations=[citation(paragraph_ids=(2,))]),
                fact(place_id="p1", citations=[citation(paragraph_ids=(2,))]),
            ],
        )

    result, _, _ = await run_research(provider, [need(), need(place_id="p1")])
    assert result["search_calls"] == 2
    assert [item["status"] for item in result["facts"]] == ["found", "unknown"]
    assert result["facts"][0]["quote"] == QUOTE
    assert any(
        item["place_id"] == "p1" and item["code"] == "paragraph_id_invalid"
        for item in result["diagnostics"]
    )


async def test_fact_for_another_day_is_not_bound_to_the_requested_day():
    calls = []

    def provider(request):
        if request.url.path.endswith("/tools/search"):
            return sources()
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            return completion([("search_place_information", {"place_id": "p0", "day": 1})])
        return final(
            body, [fact(day=2, windows=[{"day": 2, "start_time": "09:00", "end_time": "17:00"}])]
        )

    result, _, _ = await run_research(provider)
    assert result["outcome"] == "needs_information"
    assert result["facts"][0]["date"] == "2026-11-21"
    assert result["facts"][0]["status"] == "unknown"


def test_numbered_citations_bind_visitor_date_scope_and_venue_specific_rules_on_one_page():
    paragraphs = [
        "发布时间：2026年9月20日。10月7日另有公告。",
        "国庆节前（9月25日至27日），以下时间适用于普通散客。",
        "苏州博物馆本馆9:00开放，17:00闭馆，16:00停止入场；散客须在小程序预约。",
        "苏州博物馆西馆9:00开放，20:00闭馆，19:00停止入场；散客无需预约。",
        "团体参观另行预约，适用时间以团队通知为准。",
    ]
    expected = [
        ("main", "reservation_requirement", "reservation_required", True, 3),
        ("main", "last_admission", "last_admission", "16:00", 3),
        ("west", "reservation_requirement", "reservation_required", False, 4),
        ("west", "last_admission", "last_admission", "19:00", 4),
    ]
    unknown_facts = []
    proposals = []
    for place_id, field, typed_field, value, paragraph_id in expected:
        unknown_facts.append(
            {
                "place_id": place_id,
                "day": 1,
                "field": field,
                "date": "2026-09-26",
                "status": "unknown",
            }
        )
        proposals.append(
            ResearchFact.model_validate(
                fact(
                    place_id=place_id,
                    field=field,
                    value=f"普通散客，9月26日：{value}",
                    date_scope={
                        "basis": "dated",
                        "start_date": "2026-09-25",
                        "end_date": "2026-09-27",
                        "detail": "9月25日至27日",
                    },
                    windows=[],
                    citations=[citation(paragraph_ids=(2, paragraph_id))],
                    **{typed_field: value},
                )
            )
        )
    source = numbered_source(
        {
            "id": 1,
            "title": "苏州博物馆双馆参观须知",
            "url": "https://museum.example/suzhou",
            "excerpt": "\n\n".join(paragraphs),
        }
    )
    facts, diagnostics = validate_evidence(
        unknown_facts,
        proposals,
        {
            (place_id, 1): {"error": None, "sources": [source], "queried_at": "fixture-time"}
            for place_id in ("main", "west")
        },
    )

    assert diagnostics == []
    assert len(facts) == len(expected)
    for result, (place_id, field, typed_field, value, paragraph_id) in zip(facts, expected):
        assert (result["place_id"], result["field"], result["date"]) == (
            place_id,
            field,
            "2026-09-26",
        )
        assert result[typed_field] == value and usable_research_fact(result)
        assert result["quote"] == "\n\n".join([paragraphs[1], paragraphs[paragraph_id - 1]])
        assert result["citations"] == [
            {
                "source_id": 1,
                "title": source["title"],
                "url": source["url"],
                "paragraphs": [source["paragraphs"][1], source["paragraphs"][paragraph_id - 1]],
            }
        ]
        assert result["evidence_status"] == "web_reported"


@pytest.mark.parametrize(
    "field,code",
    [
        ("reservation_requirement", "reservation_structure_missing"),
        ("last_admission", "admission_structure_missing"),
    ],
)
def test_cited_prose_alone_does_not_create_a_typed_fact(field, code):
    empty = {
        "place_id": "p0",
        "day": 1,
        "field": field,
        "date": "2026-11-21",
        "status": "unknown",
    }
    source = numbered_source(
        {
            "id": 1,
            "title": "参观说明",
            "url": "https://museum.example/visit",
            "excerpt": "散客必须预约。16:00停止入场。",
        }
    )
    proposal = ResearchFact.model_validate(
        fact(field=field, value=source["paragraphs"][0]["text"], windows=[])
    )
    facts, diagnostics = validate_evidence(
        [empty],
        [proposal],
        {("p0", 1): {"error": None, "sources": [source], "queried_at": "fixture-time"}},
    )

    assert facts == [empty]
    assert [item["code"] for item in diagnostics] == [code]
    assert not usable_research_fact(facts[0])


def test_continuation_rechecks_old_web_evidence_without_changing_user_supplied_facts():
    legacy = {
        "field": "reservation_requirement",
        "status": "found",
        "evidence_status": "web_reported",
        "quote": "官方小程序可预约。",
    }
    assert carry_research_fact(legacy)["status"] == "unknown"
    assert (
        carry_research_fact({**legacy, "quote": "散客无需预约。"})["reservation_required"] is False
    )
    reported = {**legacy, "evidence_status": "user_reported", "reservation_required": True}
    assert carry_research_fact(reported) == reported


async def test_cancelled_search_leaves_an_attempt_without_private_query_or_credentials():
    trace = []
    search_started = asyncio.Event()

    async def provider(request):
        if request.url.path.endswith("/tools/search"):
            search_started.set()
            await asyncio.Future()
        return completion([("search_place_information", {"place_id": "p0", "day": 1})])

    transport = httpx2.MockTransport(provider)
    async with AsyncOpenAI(
        api_key="sdk-test-key",
        base_url="https://api.deepseek.com",
        http_client=httpx2.AsyncClient(transport=transport),
        max_retries=0,
    ) as sdk:
        model = OpenAIChatModel(
            "deepseek-flash",
            provider=OpenAIProvider(openai_client=sdk),
            profile=OpenAIModelProfile(
                openai_supports_strict_tool_definition=False,
                supports_forced_tool_choice=False,
            ),
        )
        task = asyncio.create_task(
            research_missing_information(
                model,
                [need()],
                Requirements(date="2026-11-21"),
                PLACES,
                configured(),
                RunUsage(),
                trace,
                transport=transport,
            )
        )
        await asyncio.wait_for(search_started.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert [event for event in trace if event["event"] == "research_search_attempt"] == [
        {
            "event": "research_search_attempt",
            "place_id": "p0",
            "day": 1,
            "fields": ["opening_hours"],
            "question_attached": True,
            "query_origin": "template",
        }
    ]


@pytest.mark.parametrize("kind", ["empty", "http", "format", "bad_sources"])
async def test_empty_search_and_provider_failures_have_distinct_outcomes(kind):
    calls = []

    def provider(request):
        if request.url.path.endswith("/tools/search"):
            return {
                "empty": httpx2.Response(200, json={"results": []}),
                "http": httpx2.Response(429, text="SENSITIVE-PROVIDER-BODY"),
                "format": httpx2.Response(200, text="not JSON"),
                "bad_sources": httpx2.Response(
                    200,
                    json={"results": [{"url": "javascript:bad", "title": "bad", "summary": "bad"}]},
                ),
            }[kind]
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            return completion([("search_place_information", {"place_id": "p0", "day": 1})])
        return final(body, [])

    result, _, trace = await run_research(provider)
    assert result["outcome"] == ("needs_information" if kind == "empty" else "service_error")
    search = next(event for event in trace if event["event"] == "research_search")
    assert (
        search["billable"]
        is {"empty": False, "http": False, "format": None, "bad_sources": True}[kind]
    )
    assert result["search_calls"] == (2 if kind == "empty" else 1)
    assert result["facts"][0]["status"] == "unknown"
    assert "SENSITIVE-PROVIDER-BODY" not in json.dumps(result)


@pytest.mark.parametrize("attempt", [{"place_id": "p1", "day": 1}, {"place_id": "p0", "day": 2}])
async def test_search_tool_rejects_known_but_unrequested_place_or_date(attempt):
    calls, searches = [], []

    def provider(request):
        if request.url.path.endswith("/tools/search"):
            searches.append(json.loads(request.content)["query"])
            return sources()
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            return completion([("search_place_information", attempt)])
        if len(calls) == 2:
            assert "只能查询本次补查任务" in body["messages"][-1]["content"]
            return completion([("search_place_information", {"place_id": "p0", "day": 1})])
        return final(body, [fact()])

    result, usage, _ = await run_research(provider)
    assert result["outcome"] == "complete"
    assert result["search_calls"] == len(searches) == 1
    assert usage.requests == 3
    assert "2026-11-21" in searches[0]


async def test_budget_exhaustion_is_incomplete_without_resetting_shared_usage():
    def forbidden(request):
        raise AssertionError("No provider request is allowed once the shared budget is exhausted")

    result, usage, _ = await run_research(forbidden, usage=RunUsage(requests=6))
    assert result["outcome"] == "incomplete"
    assert usage.requests == 6 and result["search_calls"] == 0
    assert "预算" in result["error"]


@pytest.mark.parametrize(
    "changes", [{"base_url": "https://compatible.example/v1"}, {"api_key": None}]
)
async def test_unavailable_official_search_does_not_send_credentials_or_call_model(changes):
    def forbidden(request):
        raise AssertionError("Do not send any credentials or model request")

    result, usage, _ = await run_research(
        forbidden, settings=configured().model_copy(update=changes)
    )
    assert result["outcome"] == "needs_information"
    assert usage.requests == 0 and result["search_calls"] == 0
