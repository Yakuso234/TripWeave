"""Numbered citations and bounded recovery, exclusively synthetic HTTP responses."""

import json

import httpx2
import pytest
from draft_helpers import packet, phase_packet
from pydantic_ai.usage import RunUsage
from test_planning_research import (
    QUOTE,
    citation,
    completion,
    fact,
    final,
    need,
    run_research,
    sources,
)
from test_planning_workflow import (
    gap,
    itinerary,
    map_response,
    requirements,
    search_plan_reply,
    tool_names,
)
from test_real_planner import configured
from test_research_planner_context import completion as planner_completion

from tripweave.planning_contracts import ResearchFact
from tripweave.planning_research import _unknown
from tripweave.real_planner import run_plan
from tripweave.research_evidence import numbered_source, validate_evidence
from tripweave.storage import Store


def evidence(proposals, *, excerpt=QUOTE, extra_sources=()):
    sources = [
        {"id": 1, "url": "https://museum.example/visit", "title": "参观说明", "excerpt": excerpt},
        *extra_sources,
    ]
    return validate_evidence(
        [_unknown("p0", 1, "opening_hours", requirements())],
        [ResearchFact.model_validate(p) for p in proposals],
        {
            ("p0", 1): {
                "error": None,
                "queried_at": "2026-11-15T00:00:00Z",
                "sources": [numbered_source(source) for source in sources],
            }
        },
    )


def test_citations_copy_selected_paragraphs_with_original_punctuation():
    paragraphs = ["普通散客，适用于11月21日。", "团队票种另行通知。", QUOTE]
    facts, diagnostics = evidence(
        [fact(citations=[citation(paragraph_ids=(1, 3))])], excerpt="\n\n".join(paragraphs)
    )
    assert not diagnostics
    assert facts[0]["quote"] == paragraphs[0] + "\n\n" + paragraphs[2]
    assert facts[0]["citations"][0]["paragraphs"] == [
        {"id": 1, "text": paragraphs[0]},
        {"id": 3, "text": paragraphs[2]},
    ]
    assert facts[0]["windows"][0]["start_time"] == "09:00"


def test_citations_keep_the_source_for_each_selected_paragraph():
    extra = {
        "id": 2,
        "url": "https://museum.example/other",
        "title": "票种说明",
        "excerpt": "当天时段适用于普通散客。",
    }
    facts, diagnostics = evidence(
        [fact(citations=[citation(), citation(2)])], extra_sources=[extra]
    )
    assert not diagnostics
    assert facts[0]["sources"] == [
        {"title": "参观说明", "url": "https://museum.example/visit"},
        {"title": "票种说明", "url": "https://museum.example/other"},
    ]
    assert facts[0]["quote"] == QUOTE + "\n\n" + extra["excerpt"]
    assert [entry["source_id"] for entry in facts[0]["citations"]] == [1, 2]


@pytest.mark.parametrize(
    "invalid,code",
    [(citation(2), "source_id_invalid"), (citation(paragraph_ids=(1, 2)), "paragraph_id_invalid")],
)
def test_partially_broken_citations_reject_the_field_without_partial_claim(invalid, code):
    facts, diagnostics = evidence([fact(citations=[citation(), invalid])])
    assert facts[0]["status"] == "unknown"
    assert not facts[0].get("citations")
    assert [item["code"] for item in diagnostics] == [code]


@pytest.mark.parametrize(
    "changes,code",
    [
        ({"citations": [citation(3)]}, "source_id_invalid"),
        ({"windows": []}, "opening_structure_missing"),
        ({"citations": [citation(paragraph_ids=(3,))]}, "paragraph_id_invalid"),
    ],
)
def test_diagnostics_locate_field_and_actual_rejection(changes, code):
    _, diagnostics = evidence([fact(**changes)])
    d = diagnostics[0]
    assert (d["place_id"], d["day"], d["field"]) == ("p0", 1, "opening_hours")
    assert d["origin"] == "program" and d["code"] == code


def test_model_unknown_reason_is_an_attributed_claim_not_program_proof():
    _, diagnostics = evidence(
        [
            {
                "place_id": "p0",
                "day": 1,
                "field": "opening_hours",
                "status": "unknown",
                "unknown_reason": "excerpt_insufficient",
                "unknown_detail": "返回的摘要没有完整开放窗口。",
            }
        ]
    )
    assert diagnostics[0]["origin"] == "model"
    assert diagnostics[0]["code"] == "excerpt_insufficient"


async def test_reextract_only_bad_field_without_researching_or_replacing_accepted_fact():
    calls, searches = [], []
    snapshots = []

    def provider(request):
        if request.url.path.endswith("/tools/search"):
            searches.append(json.loads(request.content))
            return sources()
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            return completion([("search_place_information", {"place_id": "p0", "day": 1})])
        if len(calls) == 2:
            return final(
                body,
                [
                    fact(),
                    fact(
                        field="last_admission",
                        windows=[],
                        last_admission="16:00",
                        citations=[citation(paragraph_ids=(2,))],
                    ),
                ],
            )
        prompt = json.loads(body["messages"][-1]["content"])
        assert snapshots[0]["facts"][0]["status"] == "found"
        assert snapshots[0]["diagnostics"][0]["code"] == "paragraph_id_invalid"
        assert [f["field"] for f in prompt["recovery_tasks"]] == ["last_admission"]
        assert prompt["validation_feedback"][0]["code"] == "paragraph_id_invalid"
        return final(
            body,
            [
                fact(field="last_admission", windows=[], last_admission="16:00"),
                fact(windows=[{"day": 1, "start_time": "10:00", "end_time": "11:00"}]),
            ],
        )

    result, usage, _ = await run_research(
        provider,
        [need(fields=["opening_hours", "last_admission"])],
        on_progress=lambda facts, diagnostics: snapshots.append(
            json.loads(json.dumps({"facts": facts, "diagnostics": diagnostics}))
        ),
    )
    assert result["outcome"] == "complete" and len(searches) == 1 and usage.requests == 3
    assert result["facts"][0]["windows"][0]["start_time"] == "09:00"
    assert result["facts"][1]["last_admission"] == "16:00"
    assert result["diagnostics"][0]["resolved"] is True


async def test_empty_search_uses_changed_query_once_and_recovers_from_new_sources():
    calls, searches = [], []

    def provider(request):
        body = json.loads(request.content)
        if request.url.path.endswith("/tools/search"):
            searches.append(body)
            return httpx2.Response(200, json={"results": []}) if len(searches) == 1 else sources()
        calls.append(body)
        if len(calls) == 1:
            return completion([("search_place_information", {"place_id": "p0", "day": 1})])
        if len(calls) == 2:
            return final(
                body, [{"place_id": "p0", "day": 1, "field": "opening_hours", "status": "unknown"}]
            )
        assert json.loads(body["messages"][-1]["content"])["recovery_tasks"][0]["sources"]
        return final(body, [fact()])

    result, usage, _ = await run_research(provider)
    assert result["outcome"] == "complete" and usage.requests == 3 and result["search_calls"] == 2
    assert searches[0]["query"] != searches[1]["query"]
    assert "参观须知" in searches[1]["query"]


@pytest.mark.parametrize(
    "first_scope,code",
    [
        (
            {"basis": "unconfirmed", "detail": "平日16:00停止入馆，延时开放另见公告。"},
            "date_not_applicable",
        ),
        (
            {
                "basis": "dated",
                "start_date": "2026-09-24",
                "end_date": "2026-09-24",
                "detail": "9月24日开放安排。",
            },
            "date_not_applicable",
        ),
        (None, "date_scope_missing"),
    ],
)
async def test_suzhou_visit_date_is_independent_of_source_coverage(first_scope, code):
    holiday_scope = {
        "basis": "dated",
        "start_date": "2026-09-25",
        "end_date": "2026-09-27",
        "detail": "中秋三天本馆延时开放。",
    }
    regular = "常规16:00停止入馆。9月24日同上，延时开放另见公告。"
    holiday = "9月25日至27日中秋期间，本馆19:00停止入馆。"
    stages = []

    def provider(request):
        body = json.loads(request.content)
        if request.url.path.endswith("/tools/search"):
            return sources(regular + "\n\n" + holiday if first_scope is None or stages else regular)
        if "research_search_plan" in tool_names(body):
            return search_plan_reply(body)
        first = not stages
        stages.append("extract" if first else "recover")
        if not first:
            prompt = json.loads(body["messages"][-1]["content"])
            assert prompt["validation_feedback"][0]["code"] == code
        return final(
            body,
            [
                fact(
                    field="last_admission",
                    windows=[],
                    value="最晚入场时刻",
                    last_admission="16:00" if first else "19:00",
                    citations=[{"source_id": 1, "paragraph_ids": [1 if first else 2]}],
                    date_scope=first_scope if first else holiday_scope,
                )
            ],
        )

    result, _, _ = await run_research(
        provider,
        [need(fields=["last_admission"], question="苏博本馆中秋当天18:30能否入场？")],
        prefetch=True,
        visit_date="2026-09-26",
    )
    assert stages == ["extract", "recover"]
    assert result["search_calls"] == (1 if first_scope is None else 2)
    resolved = result["facts"][0]
    assert resolved["date"] == "2026-09-26"
    assert resolved["date_scope"] == holiday_scope
    assert resolved["last_admission"] == "19:00"


@pytest.mark.parametrize(
    "place_id, source_id, fetch_status, different_date",
    [
        ("p0", 1, 200, False),
        ("p0", 1, 404, False),
        ("p0", 2, None, True),
        ("p1", 1, None, False),
    ],
)
async def test_prefetched_research_uses_only_in_scope_followups(
    place_id, source_id, fetch_status, different_date
):
    source_url = "https://museum.example/visit"
    missing_excerpt = (
        "2026-11-20开放时间09:00至17:00。"
        if different_date
        else "本页列出参观说明，摘要没有完整营业时间。"
    )
    question = "请确认这家景点在当天的开放窗口。"
    authored_query = "游客参观指南 秋季开放时间"
    searches, fetches = [], []

    def provider(request):
        if request.url.host != "api.deepseek.com":
            return map_response(request)
        body = json.loads(request.content)
        if request.url.path.endswith("/tools/search"):
            searches.append(body)
            return sources(missing_excerpt) if len(searches) == 1 else sources()
        if request.url.path.endswith("/tools/fetch"):
            fetches.append(body)
            assert fetch_status is not None
            return httpx2.Response(fetch_status, json={"title": "参观说明", "content": QUOTE})
        context = json.loads(body["messages"][-1]["content"])
        if "research_search_plan" in tool_names(body):
            return search_plan_reply(body)
        if "research_report" in tool_names(body):
            if "tasks" in context:
                proposal = {
                    "place_id": "p0",
                    "day": 1,
                    "field": "opening_hours",
                    "status": "unknown",
                    "unknown_reason": "date_not_applicable"
                    if different_date
                    else "excerpt_insufficient",
                    "unknown_detail": "摘要仅覆盖前一天。"
                    if different_date
                    else "摘要未给完整开放窗口。",
                }
                return completion(
                    [
                        (
                            "research_report",
                            {
                                "facts": [proposal],
                                "followups": [
                                    {
                                        "place_id": place_id,
                                        "day": 1,
                                        "query": authored_query,
                                        "source_id": source_id,
                                    }
                                ],
                            },
                        )
                    ]
                )
            evidence = context["recovery_tasks"][0]["sources"][0]
            assert evidence["url"] == source_url
            assert evidence["paragraphs"] == [{"id": 1, "text": QUOTE}]
            return final(body, [fact(citations=[citation(evidence["id"])])])
        if "review_report" in tool_names(body):
            return planner_completion(
                "review_report", {"summary": "合成通过", "suggestions": []}, 1
            )
        needs = [need(question=question)] if context["task"] == "first_draft" else []
        return planner_completion(
            "draft_proposal", phase_packet(context, itinerary(), needs=needs), 1
        )

    result = await run_plan(
        requirements(must_visit=["接口景点0"]),
        "deepseek",
        configured(),
        transport=httpx2.MockTransport(provider),
    )
    assert result["outcome"] == "ready", result
    assert searches[0]["ori_question"] == question
    assert searches[0]["query"] == "接口景点0 开放时间"
    assert fetches == ([{"url": source_url}] if fetch_status is not None else [])
    assert len(searches) == result["research_search_calls"] == (1 if fetch_status == 200 else 2)
    assert result["research_fetch_calls"] == len(fetches)
    charge = result["api_cost_estimate"].get("fetch")
    if fetches:
        assert charge["confirmed_billable"] == (1 if fetch_status == 200 else 0)
    else:
        assert charge is None
    if fetch_status != 200:
        query = searches[1]["query"]
        assert searches[1]["ori_question"] == question
        if place_id == "p0":
            assert query == authored_query
        else:
            assert query == "接口景点0 开放时间 参观说明"
    assert result["research_facts"][0]["quote"] == QUOTE
    if different_date:
        assert any(
            d["code"] == "date_not_applicable" and d["origin"] == "model" and d["resolved"]
            for d in result["research_diagnostics"]
        )


async def test_bad_extraction_with_insufficient_budget_is_incomplete_and_keeps_good_field():
    calls = []

    def provider(request):
        if request.url.path.endswith("/tools/search"):
            return sources()
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            return completion([("search_place_information", {"place_id": "p0", "day": 1})])
        return final(body, [fact(), fact(field="last_admission", windows=[])])

    result, usage, _ = await run_research(
        provider, [need(fields=["opening_hours", "last_admission"])], usage=RunUsage(requests=3)
    )
    assert result["outcome"] == "incomplete" and usage.requests == 5 and len(calls) == 2
    assert result["facts"][0]["status"] == "found"
    assert any(d["code"] == "recovery_budget_insufficient" for d in result["diagnostics"])


async def test_recovery_respects_total_search_cap_and_uses_remaining_slot(monkeypatch):
    monkeypatch.setattr("tripweave.planning_research.MAX_SEARCHES", 5)
    calls, searches = [], []
    pairs = [(pid, day) for pid in ("p0", "p1") for day in (1, 2)]

    def provider(request):
        if request.url.path.endswith("/tools/search"):
            searches.append(request)
            return httpx2.Response(200, json={"results": []})
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            return completion(
                [("search_place_information", {"place_id": pid, "day": day}) for pid, day in pairs]
            )
        if len(calls) == 3:
            prompt = json.loads(body["messages"][-1]["content"])
            assert [(t["place_id"], t["day"]) for t in prompt["recovery_tasks"]] == [pairs[0]]
        return final(body, [])

    result, usage, _ = await run_research(
        provider, [need(place_id=pid, day=day) for pid, day in pairs]
    )
    assert result["outcome"] == "needs_information" and usage.requests == 3
    assert result["search_calls"] == len(searches) == 5
    assert {
        (d["place_id"], d["day"])
        for d in result["diagnostics"]
        if d["code"] == "search_budget_exhausted"
    } == set(pairs[1:])


async def test_recovery_prioritizes_required_stop_in_bounded_batch():
    searches, recoveries = [], []
    requested_ids = ["p1", "p2", "p3", "p4", "p0"]
    needs = [need(place_id=pid) for pid in requested_ids]

    def provider(request):
        if request.url.host != "api.deepseek.com":
            return map_response(request)
        if request.url.path.endswith("/tools/search"):
            searches.append(request)
            return sources() if len(searches) > 5 else httpx2.Response(200, json={"results": []})
        body = json.loads(request.content)
        context = json.loads(body["messages"][-1]["content"])
        if "research_search_plan" in tool_names(body):
            return search_plan_reply(body)
        if "research_report" in tool_names(body):
            if "tasks" in context:
                return final(body, [])
            recoveries.extend(task["place_id"] for task in context["recovery_tasks"])
            return final(body, [fact()])
        if "review_report" in tool_names(body):
            return planner_completion(
                "review_report", {"summary": "合成通过", "suggestions": []}, 1
            )
        return planner_completion(
            "draft_proposal",
            phase_packet(
                context, itinerary(), needs=needs if context["task"] == "first_draft" else []
            ),
            1,
        )

    result = await run_plan(
        requirements(must_visit=["接口景点0"]),
        "deepseek",
        configured(),
        transport=httpx2.MockTransport(provider),
    )
    assert result["outcome"] == "ready", result
    assert len(searches) == result["research_search_calls"] == 8
    assert recoveries == ["p0", "p1", "p2"]
    assert {f["place_id"] for f in result["research_facts"] if f["status"] == "found"} == {"p0"}
    assert {
        d["place_id"]
        for d in result["research_diagnostics"]
        if d["code"] == "search_budget_exhausted"
    } == {"p3", "p4"}


async def test_transient_search_timeout_can_recover_without_claiming_data_is_absent():
    calls, searches = [], []

    def provider(request):
        if request.url.path.endswith("/tools/search"):
            searches.append(request)
            if len(searches) == 1:
                raise httpx2.ReadTimeout("PRIVATE-EXCEPTION-TEXT", request=request)
            return sources()
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            return completion([("search_place_information", {"place_id": "p0", "day": 1})])
        return final(body, [] if len(calls) == 2 else [fact()])

    result, usage, _ = await run_research(provider)
    assert result["outcome"] == "complete" and usage.requests == 3 and len(searches) == 2
    assert result["diagnostics"][0]["code"] == "search_timeout"
    assert result["diagnostics"][0]["resolved"] is True
    assert "PRIVATE-EXCEPTION-TEXT" not in json.dumps(result)


@pytest.mark.parametrize("required", [False, True])
async def test_unknown_returns_to_planner_and_cannot_be_hidden_for_required_place(
    required, tmp_path
):
    calls = []

    def provider(request):
        if request.url.host != "api.deepseek.com":
            return map_response(request)
        if request.url.path.endswith("/tools/search"):
            return sources()
        body = json.loads(request.content)
        calls.append(body)
        names = tool_names(body)
        if "research_search_plan" in names:
            return search_plan_reply(body, len(calls))
        if "review_report" in names:
            return planner_completion(
                "review_report", {"summary": "合成复核通过。", "suggestions": []}, len(calls)
            )
        if "research_report" in names:
            return final(
                body, [{"place_id": "p0", "day": 1, "field": "opening_hours", "status": "unknown"}]
            )
        if len(calls) == 1:
            return planner_completion(
                "draft_proposal", packet(itinerary(), needs=gap()["needs"]), len(calls)
            )
        prompt = json.loads(body["messages"][-1]["content"])
        assert prompt["research_feedback"][0]["code"] == "model_unknown_unspecified"
        plan = itinerary()
        if not required:
            plan["stops"][0]["place_id"] = "p1"
        queries = None if not required and len(calls) == 4 else []
        return planner_completion(
            "draft_proposal", phase_packet(prompt, plan, queries=queries), len(calls)
        )

    req = requirements(selected_attractions=[{"id": "p0", "name": "接口景点0"}] if required else [])
    result = await run_plan(req, "deepseek", configured(), transport=httpx2.MockTransport(provider))
    assert result["outcome"] == "ready", result
    if required:
        assert result["itinerary"]["stops"][0]["place_id"] == "p0"
        assert result["opening_checks"][0]["place_id"] == "p0"
    else:
        assert result["itinerary"]["stops"][0]["place_id"] == "p1"
    store = Store(str(tmp_path / "diagnostics.db"))
    store.initialize()
    trip = store.create_trip(req.model_dump(mode="json"))
    stored = {
        **result,
        "id": "diagnosed",
        "trip_id": trip["id"],
        "mode": "deepseek",
        "base_version": 0,
        "requirements_revision": 1,
    }
    store.add_candidate(stored)
    store.dispose()
    reopened = Store(str(tmp_path / "diagnostics.db"))
    assert (
        reopened.get_candidate(trip["id"], "diagnosed")["research_diagnostics"]
        == result["research_diagnostics"]
    )
    reopened.dispose()
