"""Run a measured, optional detour through the evidence-first planning graph."""

import json
from collections import Counter

import httpx2
import pytest
from draft_helpers import packet, reply
from test_evidence_first_workflow import skeleton_for
from test_planning_workflow import itinerary, map_response, requirements
from test_real_planner import configured

from tripweave.real_planner import run_plan


@pytest.mark.parametrize("decision", ["keep", "omit", "unknown_route"])
async def test_measured_detour_reaches_first_draft_without_revision(decision):
    plan = itinerary()
    anchor = dict(plan["stops"][0], place_id="p0", start_time="12:00", end_time="13:00")
    visit = dict(anchor, place_id="p1", start_time="10:00", end_time="11:00")
    start = dict(anchor, place_id="o", kind="transit", start_time="09:00", end_time="09:05")
    plan["stops"] = [start, visit, anchor]
    expected = dict(plan, stops=[start, anchor]) if decision == "omit" else plan
    places_by_coord = {"121.47,31.23": "o", "121.471,31.23": "p0", "121.472,31.23": "p1"}
    minutes = {("o", "p1"): 35, ("p1", "p0"): 40, ("o", "p0"): 10}
    direction_calls = Counter()
    phases = []

    def provider(request):
        if "/direction/" in request.url.path:
            edge = tuple(
                places_by_coord[request.url.params[key]] for key in ("origin", "destination")
            )
            direction_calls[edge] += 1
            paths = [{"duration": str(60 * minutes[edge]), "distance": "500"}]
            if decision == "unknown_route" and edge == ("o", "p0"):
                paths = []
            return httpx2.Response(200, json={"status": "1", "route": {"paths": paths}})
        if request.url.host != "api.deepseek.com":
            return map_response(request)
        body = json.loads(request.content)
        tool = body["tools"][0]["function"]["name"]
        phases.append(tool)
        if tool == "plan_skeleton":
            return reply(tool, skeleton_for(plan))
        if tool == "draft_proposal":
            prompt = json.loads(body["messages"][-1]["content"])
            assert prompt["task"] == "first_draft"
            assert direction_calls == Counter({edge: 1 for edge in minutes})
            if decision == "unknown_route":
                assert "route_tradeoff" not in prompt
            else:
                evidence = prompt["route_tradeoff"]
                assert evidence["day"] == 1
                assert evidence["change"] == "omit_optional"
                assert evidence["current_path"] == ["o", "p1", "p0"]
                assert evidence["alternative_path"] == ["o", "p0"]
                assert (evidence["current_minutes"], evidence["alternative_minutes"]) == (75, 10)
            return reply(tool, packet(expected, queries=[]))
        assert tool == "review_report"
        return reply(tool, {"summary": "合成校验通过", "suggestions": []})

    result = await run_plan(
        requirements(transport="walking", max_transport_minutes=30, must_visit=["接口景点0"]),
        "deepseek",
        configured().model_copy(update={"evidence_first": True}),
        transport=httpx2.MockTransport(provider),
    )
    assert result["outcome"] == "ready", (result["error"], result["issues"])
    assert phases == ["plan_skeleton", "draft_proposal", "review_report"]
    assert result["itinerary"] == expected
    assert result["daily_metrics"][0]["transport_minutes"] == (10 if decision == "omit" else 75)
    assert direction_calls == Counter({edge: 1 for edge in minutes})
    (tradeoff,) = [item for item in result["trace"] if item["event"] == "route_tradeoff"]
    assert tradeoff["status"] == ("unavailable" if decision == "unknown_route" else "measured")
    assert tradeoff["query_count"] == 1
    assert not result["issues"]
