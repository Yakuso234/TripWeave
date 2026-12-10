"""Exercise the checker over synthetic SDK traffic."""

import asyncio
import json

import httpx2
import pytest
from draft_helpers import reply
from openai import AsyncOpenAI
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.profiles.openai import OpenAIModelProfile
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.usage import RunUsage

from tripweave import planning_check
from tripweave.model_usage import ModelUsageRecorder
from tripweave.planning_check import SemanticCheckSession
from tripweave.settings import Settings

CASES = [
    {
        "id": "visit",
        "kind": "must_visit_replacement",
        "context": {"evidence": {"request": "用户明确要求游览原地点。"}},
    },
    {
        "id": "station",
        "kind": "ambiguous_place_purpose",
        "context": {"evidence": {"draft": "草稿安排在出站口集合。"}},
    },
]


def report(case_id, assessment, refs):
    return {
        "case_id": case_id,
        "assessment": assessment,
        "reason": "依据本项输入判断",
        "suggestion": None,
        "evidence_refs": refs,
    }


async def check(provider, cases=CASES, *, requests=0):
    settings = Settings(_env_file=None, max_requests=2, checker_max_tokens=2048)
    recorder = ModelUsageRecorder(settings.max_requests)
    trace = []
    async with AsyncOpenAI(
        api_key="sdk-check-fixture",
        base_url="https://api.deepseek.com",
        max_retries=0,
        http_client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(provider),
            event_hooks={"request": [recorder.request], "response": [recorder.response]},
        ),
    ) as sdk:
        model = OpenAIChatModel(
            settings.model_for("checker"),
            provider=OpenAIProvider(openai_client=sdk),
            profile=OpenAIModelProfile(
                openai_chat_supports_max_completion_tokens=False,
                openai_supports_strict_tool_definition=False,
                supports_forced_tool_choice=False,
            ),
        )
        result = await SemanticCheckSession(
            model, settings, RunUsage(requests=requests), recorder, trace
        ).check(cases)
    return result, recorder.snapshot(settings), trace


async def test_checker_batches_cases_and_reports_only_from_given_evidence():
    def provider(request):
        assert request.url.path == "/chat/completions"
        body = json.loads(request.content)
        assert body["model"] == "deepseek-flash"
        assert body["reasoning_effort"] == "low" and body["max_tokens"] == 2048
        assert [tool["function"]["name"] for tool in body["tools"]] == ["semantic_check_report"]
        assert json.loads(body["messages"][-1]["content"])["cases"] == CASES
        return reply(
            "semantic_check_report",
            {
                "reports": [
                    report("station", "supported", ["draft"]),
                    report("visit", "uncertain", []),
                ]
            },
        )

    results, observation, trace = await check(provider)
    assert [result.case_id for result in results] == ["visit", "station"]
    assert trace == []
    [call] = observation["model_calls"]
    assert (call["role"], call["phase"], call["output_tokens"]) == ("checker", "semantic_check", 20)
    assert observation["budget"]["checker_max_output_tokens"] == 2048


@pytest.mark.parametrize(
    ("station_report", "reason"),
    [
        (None, "report_scope"),
        (report("visit", "uncertain", []), "report_scope"),
        (report("irrelevant", "uncertain", []), "report_scope"),
        (report("station", "supported", ["request"]), "report_evidence"),
        (report("station", "supported", []), "report_evidence"),
    ],
)
async def test_checker_rejects_invalid_batch_reports(station_report, reason):
    def provider(_):
        reports = [report("visit", "uncertain", [])]
        if station_report:
            reports.append(station_report)
        return reply("semantic_check_report", {"reports": reports})

    results, observation, [event] = await check(provider)
    assert results is None and observation["model_http_attempts"] == 1
    assert event["reason"] == reason


async def test_checker_budget_exhaustion_and_provider_failure_are_advisory():
    def failed(_):
        return httpx2.Response(429, json={"error": "LIMIT"})

    results, observation, [event] = await check(failed)
    assert results is None and observation["model_http_attempts"] == 1
    assert event["event"] == "checker_unavailable"

    results, observation, [event] = await check(failed, requests=1)
    assert results is None and observation["model_http_attempts"] == 0
    assert event["reason"] == "UsageLimitExceeded"


async def test_checker_timeout_releases_the_planner(monkeypatch):
    monkeypatch.setattr(planning_check, "CHECK_TIMEOUT", 0.2)

    async def delayed(_):
        await asyncio.Event().wait()

    results, observation, [event] = await asyncio.wait_for(check(delayed), 1)
    assert results is None and observation["model_http_attempts"] == 1
    assert event["reason"] == "TimeoutError"


@pytest.mark.parametrize(
    ("cases", "reason"),
    [
        ([CASES[0], CASES[0]], "duplicate_case"),
        ([{**CASES[0], "kind": "general_review"}], "invalid_case"),
        ([{**CASES[0], "context": {}}], "invalid_case"),
    ],
)
async def test_checker_does_not_call_supplier_for_unscoped_cases(cases, reason):
    def provider(request):
        raise AssertionError(request.url.path)

    results, observation, [event] = await check(provider, cases)
    assert results is None and observation["model_http_attempts"] == 0
    assert event["reason"] == reason
