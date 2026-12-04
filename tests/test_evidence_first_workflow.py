"""Exercise the default evidence-first graph through synthetic supplier HTTP."""

import json

import httpx2
import pytest
from draft_helpers import packet, reply
from test_planning_research import fact, sources
from test_planning_workflow import gap, itinerary, map_response, requirements, search_plan_reply
from test_real_planner import configured

from tripweave.real_planner import run_plan


def skeleton(*, place_id="p0", needs=None):
    return {
        "hotel_id": None,
        "stops": [
            {
                "day": 1,
                "place_id": place_id,
                "kind": "activity",
                "duration_minutes": 60,
                "rationale": "符合用户兴趣",
            }
        ],
        "query_requests": [],
        "information_needs": needs or [],
    }


@pytest.mark.parametrize("opening_status", [None, "found", "unknown"])
async def test_timed_draft_receives_routes_and_requested_facts_upfront(monkeypatch, opening_status):
    monkeypatch.delenv("TRIPWEAVE_EVIDENCE_FIRST")
    events, saved = [], []

    async def persist(snapshot):
        saved.append(snapshot)

    def provider(request):
        if request.url.host != "api.deepseek.com":
            if "/direction/" in request.url.path:
                assert not saved
                events.append("route")
            return map_response(request)
        if request.url.path.endswith("/tools/search"):
            events.append("search")
            return sources()
        body = json.loads(request.content)
        tool = body["tools"][0]["function"]["name"]
        prompt = json.loads(body["messages"][-1]["content"])
        events.append(tool)
        if tool == "plan_skeleton":
            assert prompt["task"] == "skeleton"
            return reply(tool, skeleton(needs=gap()["needs"] if opening_status else []))
        if tool == "research_search_plan":
            return search_plan_reply(body)
        if tool == "research_report":
            opening = (
                fact()
                if opening_status == "found"
                else {"place_id": "p0", "day": 1, "field": "opening_hours", "status": "unknown"}
            )
            return reply(tool, {"facts": [opening]})
        if tool == "draft_proposal":
            assert prompt["task"] == "first_draft" and prompt["draft"] is None
            assert prompt["skeleton"]["stops"][0]["duration_minutes"] == 60
            assert prompt["skeleton_routes"][0]["duration_minutes"] == 5
            assert bool(prompt["planning_facts"]) == bool(opening_status)
            if opening_status:
                assert prompt["planning_facts"][0]["status"] == opening_status
            return reply(tool, packet(itinerary(), queries=[]))
        assert tool == "review_report"
        return reply(tool, {"summary": "合成校验通过", "suggestions": []})

    result = await run_plan(
        requirements(),
        "deepseek",
        configured(),
        transport=httpx2.MockTransport(provider),
        on_draft=persist,
    )
    waiting = opening_status == "unknown"
    assert result["outcome"] == ("needs_information" if waiting else "ready"), result
    if waiting:
        assert result["itinerary"] is None and result["draft"] == itinerary()
        assert result["issues"][0]["missing_fields"] == ["opening_hours"]
    assert result["planning_protocol"] == "evidence_first"
    assert events == [
        "plan_skeleton",
        "route",
        *(["research_search_plan", "search", "research_report"] if opening_status else []),
        "draft_proposal",
        *([] if waiting else ["review_report"]),
    ]
    assert (
        saved[0]["phase"] == "first_draft" and saved[0]["route_table"][0]["duration_minutes"] == 5
    )
    assert result["query_log"][0]["phase"] == "skeleton_evidence"


async def test_repeated_invalid_skeleton_cannot_issue_queries_or_create_a_draft(monkeypatch):
    monkeypatch.delenv("TRIPWEAVE_EVIDENCE_FIRST")
    prompts = []

    def provider(request):
        if request.url.host != "api.deepseek.com":
            assert "/direction/" not in request.url.path
            return map_response(request)
        body = json.loads(request.content)
        prompts.append(json.loads(body["messages"][-1]["content"]))
        assert body["tools"][0]["function"]["name"] == "plan_skeleton"
        return reply("plan_skeleton", skeleton(place_id="unknown"))

    result = await run_plan(
        requirements(), "deepseek", configured(), transport=httpx2.MockTransport(provider)
    )
    assert result["outcome"] == "incomplete" and result["draft"] is None
    assert len(prompts) == 2 and prompts[1]["validation_issues"][0]["code"] == "identity"
    assert result["query_log"] == []
