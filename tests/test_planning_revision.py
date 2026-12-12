"""Run delegated revisions through the production graph with simulated providers."""

import asyncio
import json
from copy import deepcopy

import httpx2
import pytest
from draft_helpers import packet, phase_packet, reply
from test_evidence_first_workflow import skeleton_for
from test_planning_workflow import itinerary, map_response, requirements, tool_names
from test_real_planner import configured

from tripweave.domain import Itinerary
from tripweave.planning_continuation import saved_edit_evidence
from tripweave.planning_contracts import validate_research_facts
from tripweave.real_planner import run_plan


def replacement(draft, day):
    return {"day": day, "stops": [stop for stop in draft["stops"] if stop["day"] == day]}


def test_edit_carries_applicable_cutoff_and_pending_opening():
    req = requirements()
    cutoff = {
        "place_id": "p0",
        "day": 1,
        "date": req.date.isoformat(),
        "field": "last_admission",
        "last_admission": "16:00",
        "status": "found",
        "evidence_status": "web_reported",
        "citations": [{"source_id": 1, "paragraph_ids": [1]}],
    }
    pending = {**cutoff, "status": "awaiting_user_confirmation"}
    source = {
        "research_facts": [
            cutoff,
            {**cutoff, "place_id": "branch"},
            {**cutoff, "date": "2000-01-01"},
        ],
        "opening_checks": [pending, {**pending, "place_id": "branch"}],
    }
    inherited = saved_edit_evidence(req, source, {"p0"})
    assert inherited == {"research_facts": [cutoff], "unconfirmed_openings": [("p0", 1)]}
    late = itinerary()
    late["stops"][0].update(start_time="16:20", end_time="17:00")
    issues = validate_research_facts(Itinerary.model_validate(late), inherited["research_facts"])
    assert [issue["code"] for issue in issues] == ["reported_last_admission"]
    source["research_facts"].append({**cutoff, "status": "unknown", "evidence_status": "unknown"})
    assert saved_edit_evidence(req, source, {"p0"})["research_facts"] == []


@pytest.mark.parametrize("scenario", ["direct", "parallel", "conflict", "outside_scope"])
async def test_five_day_user_edit_starts_with_patch_and_preserves_untouched_days(scenario):
    req = requirements(
        days=5,
        nights=4,
        hotel_id="h",
        booking_query="上海博物馆",
        booking_day=3,
        booking_start="10:00",
        booking_end="11:00",
    )
    original = itinerary(days=5)
    original["hotel_id"] = "h"
    original["stops"][2].update(place_id="b", kind="booking")
    original["stops"][1]["title"] = "总统府"
    original["stops"][3]["title"] = "六朝博物馆"
    original["stops"].extend(
        [
            {
                "day": day,
                "place_id": "h",
                "kind": "hotel",
                "start_time": "18:00",
                "end_time": "18:30",
                "title": "",
                "reason": "回酒店",
            }
            for day in range(1, 5)
        ]
    )
    original["stops"].extend(
        {
            "day": 5,
            "place_id": place,
            "kind": kind,
            "start_time": start,
            "end_time": end,
            "title": "",
            "reason": "末日行李和返站",
        }
        for place, kind, start, end in (
            ("h", "luggage_dropoff", "09:00", "09:10"),
            ("h", "luggage_pickup", "15:30", "15:45"),
            ("o", "departure", "17:30", "18:00"),
        )
    )
    original["stops"].sort(key=lambda stop: (stop["day"], stop["start_time"]))
    edited = deepcopy(original)
    for stop in edited["stops"]:
        if stop["day"] in {2, 4} and stop["kind"] == "activity":
            stop.update(start_time="11:00", end_time="12:00")
    phases = []
    walking = []
    child_started, main_working = asyncio.Event(), asyncio.Event()
    notes = (
        "只调整总统府和六朝博物馆那两天的接驳，其他日期保持原样。"
        if scenario == "direct"
        else "只改第2、4天的接驳，其他日期保持原样。"
    )

    def output(days, **extra):
        return {
            "patch": {"days": days},
            "protected_days": [1, 3, 5],
            "query_requests": [],
            "information_needs": [],
            "assumptions": [],
            **extra,
        }

    async def provider(request):
        if request.url.host != "api.deepseek.com":
            if request.url.path.endswith("/direction/walking"):
                walking.append(request.url.params["destination"])
            return map_response(request)
        body = json.loads(request.content)
        tools = tool_names(body)
        messages = body["messages"]
        prompt = json.loads(next(row["content"] for row in messages if row["role"] == "user"))
        reply_from_tool = next(
            (json.loads(row["content"]) for row in reversed(messages) if row["role"] == "tool"),
            None,
        )
        if tools == {"initial_precheck"}:
            return reply("initial_precheck", {"reason": "无问题", "suggestions": []})
        if tools == {"revision_patch"}:
            phases.append("child")
            assert prompt["task"]["days"] == [4]
            child_started.set()
            await asyncio.wait_for(main_working.wait(), 2)
            return reply("revision_patch", {"days": [replacement(edited, 4)], "reason": "调整接驳"})
        assert "draft_proposal" in tools
        assert prompt["task"] == "revision" and prompt["previous_plan"] is None
        assert prompt["draft"] == original and prompt["revision_request"] == notes
        assert prompt["revision_days"] == []
        if reply_from_tool is None:
            phases.append("first_patch")
            assert any(
                row["id"].startswith("planning_facts:")
                and row["preview"].get("last_admission") == "16:00"
                for row in prompt["evidence_catalog"]
            )
            assert any(
                row["id"].startswith("opening_checks:") for row in prompt["evidence_catalog"]
            )
            routes = [
                row["preview"]
                for row in prompt["evidence_catalog"]
                if row["id"].startswith("route_table:") and row["preview"]["day"] in {2, 4}
            ]
            assert [row["duration_minutes"] for row in routes] == [13, 5, 5, 5]
            assert "121.472,31.23" not in walking
            assert "121.474,31.23" in walking
            if scenario == "direct":
                return reply("draft_proposal", output([replacement(edited, day) for day in [2, 4]]))
            if scenario == "conflict":
                return reply(
                    "draft_proposal",
                    output(
                        [],
                        scope_conflict={
                            "day": 5,
                            "question": "若改用新交通安排，第5天必须提前取行李，可接受吗？",
                            "options": ["保持第5天，放弃这项调整", "允许提前取行李"],
                        },
                    ),
                )
            if scenario == "outside_scope":
                modified = replacement(edited, 5)
                modified["stops"][-1]["reason"] = "用户未要求修改的返站安排"
                return reply("draft_proposal", output([modified], scope_reason="同时调整返站"))
            return reply(
                "assign_revision",
                {
                    "task": {
                        "days": [4],
                        "objective": "调整第四天接驳",
                        "preserve": ["保留住宿"],
                        "effort": "low",
                        "evidence_ids": [],
                    }
                },
                1,
            )
        if reply_from_tool["status"] == "started":
            await asyncio.wait_for(child_started.wait(), 2)
            phases.append("main")
            main_working.set()
            return reply(
                "collect_revision_proposals",
                {
                    "direct_patch": {
                        "days": [replacement(edited, 2)],
                    }
                },
                2,
            )
        assert reply_from_tool["status"] == "review"
        assert reply_from_tool["draft"] == edited
        phases.append("review")
        return reply(
            "draft_proposal", output([], revision_batch_id=reply_from_tool["revision_batch_id"]), 3
        )

    settings = configured().model_copy(
        update={
            "assisted_planning": True,
            "evidence_first": True,
            "max_requests": 18,
        }
    )
    prior = {
        "itinerary": original,
        "requirements": req.model_dump(mode="json"),
        "places": [],
        "revision_request": notes,
        "research_facts": [
            {
                "place_id": "p1",
                "day": 2,
                "field": "last_admission",
                "last_admission": "16:00",
                "evidence_status": "web_reported",
                "status": "found",
                "value": "最晚入场 16:00",
                "date": "2026-11-22",
            }
        ],
        "unconfirmed_openings": [("p3", 4)],
        "route_table": [
            {
                "origin_id": "h",
                "destination_id": "p1",
                "status": "map_estimate",
                "mode": "步行",
                "checked_modes": ["walking"],
                "duration_minutes": 13,
            },
            {
                "origin_id": "h",
                "destination_id": "p3",
                "status": "unknown",
                "duration_minutes": None,
            },
        ],
    }
    result = await run_plan(
        req, "deepseek", settings, previous_plan=prior, transport=httpx2.MockTransport(provider)
    )
    if scenario in {"conflict", "outside_scope"}:
        assert result["draft"] == original
        assert result["outcome"] == (
            "needs_user_decision" if scenario == "conflict" else "incomplete"
        )
        if scenario == "conflict":
            assert result["user_decision"]["day"] == 5
        else:
            assert "明确要求保留" in result["error"]
    else:
        assert result["outcome"] == "ready", (result["error"], result["issues"])
        assert result["itinerary"] == edited
        assert all(
            replacement(result["itinerary"], day) == replacement(original, day) for day in (1, 3, 5)
        )
    assert phases == (
        ["first_patch", "child", "main", "review"] if scenario == "parallel" else ["first_patch"]
    )


@pytest.mark.parametrize("available", [True, False])
async def test_user_edit_can_query_new_route_before_changing_stops(available):
    req = requirements(transport="walking")
    original = itinerary()
    revised = deepcopy(original)
    revised["stops"][0].update(place_id="p1", reason="替换为已核实接驳的地点")
    expected = revised if available else original
    query = {
        "kind": "route",
        "origin_id": "o",
        "destination_id": "p1",
        "transport": "walking",
        "purpose": "route_comparison",
        "reason": "第1天换到p1，比较出发点至首站的步行",
    }
    order = []

    def provider(request):
        if request.url.host != "api.deepseek.com":
            if request.url.path.endswith("/direction/walking"):
                is_alternative = request.url.params["destination"] == "121.472,31.23"
                order.append("alternative" if is_alternative else "baseline")
                if is_alternative and not available:
                    return httpx2.Response(200, json={"status": "1", "route": {"paths": []}})
            return map_response(request)
        body = json.loads(request.content)
        tools = tool_names(body)
        if tools == {"initial_precheck"}:
            return reply("initial_precheck", {"reason": "无问题", "suggestions": []})
        prompt = json.loads(
            next(row["content"] for row in body["messages"] if row["role"] == "user")
        )
        assert prompt["draft"] == original
        if order == ["baseline"]:
            order.append("request")
            return reply("draft_proposal", phase_packet(prompt, original, queries=[query]))
        assert order == ["baseline", "request", "alternative"]
        order.append("patch")
        evidence = next(
            item["preview"]
            for item in prompt["evidence_catalog"]
            if item["id"].startswith("evidence_results:")
        )
        assert evidence["query"]["destination_id"] == "p1"
        assert evidence["query"]["purpose"] == "route_comparison"
        assert evidence["query"]["reason"] == query["reason"]
        if available:
            assert evidence["duration_minutes"] == 5
        else:
            assert evidence["code"] == "route_unavailable"
        return reply("draft_proposal", phase_packet(prompt, expected, queries=[]))

    result = await run_plan(
        req,
        "deepseek",
        configured().model_copy(update={"assisted_planning": True, "evidence_first": True}),
        previous_plan={
            "itinerary": original,
            "requirements": {**req.model_dump(mode="json"), "transport": "mixed"},
            "places": [],
            "revision_request": "只在可步行到达时换景点",
            "route_table": [
                {
                    "origin_id": "o",
                    "destination_id": "p0",
                    "status": "map_estimate",
                    "mode": "公共交通",
                    "duration_minutes": 20,
                }
            ],
        },
        transport=httpx2.MockTransport(provider),
    )
    assert result["outcome"] == "ready", (result["error"], result["issues"])
    assert result["itinerary"] == expected
    assert order == ["baseline", "request", "alternative", "patch"]


async def test_user_edit_with_new_date_rebuilds_skeleton_before_timing():
    req = requirements()
    original = itinerary()
    request_text = "换到新的旅行日期，保留博物馆"
    order = []

    def provider(request):
        if request.url.host != "api.deepseek.com":
            if request.url.path.endswith("/direction/walking"):
                order.append("route")
            return map_response(request)
        body = json.loads(request.content)
        tool = body["tools"][0]["function"]["name"]
        prompt = json.loads(body["messages"][-1]["content"])
        if tool == "plan_skeleton":
            assert prompt["previous_plan"]["revision_request"] == request_text
            order.append("skeleton")
            return reply(tool, skeleton_for(original))
        if tool == "review_report":
            return reply(tool, {"summary": "合成校验通过", "suggestions": []})
        assert prompt["task"] == "first_draft"
        assert [row["duration_minutes"] for row in prompt["skeleton_routes"]] == [5]
        order.append("timing")
        return reply(tool, packet(original, queries=[]))

    result = await run_plan(
        req,
        "deepseek",
        configured().model_copy(update={"evidence_first": True}),
        previous_plan={
            "itinerary": original,
            "requirements": {**req.model_dump(mode="json"), "date": "2026-11-20"},
            "places": [],
            "revision_request": request_text,
        },
        transport=httpx2.MockTransport(provider),
    )
    assert result["outcome"] == "ready", (result["error"], result["issues"])
    assert order == ["skeleton", "route", "timing"]


@pytest.mark.parametrize(
    "followup", ["none", "existing", "external", "invalid_scope", "invalid_time"]
)
async def test_main_reviews_delegated_repair_and_controls_evidence(followup):
    final = itinerary(days=2)
    initial = deepcopy(final)
    for stop in initial["stops"]:
        stop["start_time"] = "09:03"
    final["stops"][0]["reason"] = "主规划直接修第一天。"
    final["stops"][1]["reason"] = "子规划修第二天。"
    child_started = asyncio.Event()
    main_worked = asyncio.Event()
    phases = []
    selected = {}

    async def provider(request):
        if request.url.host != "api.deepseek.com":
            return map_response(request)
        body = json.loads(request.content)
        names = tool_names(body)
        messages = body["messages"]
        prompt = json.loads(next(row["content"] for row in messages if row["role"] == "user"))
        tool_output = next(
            (json.loads(row["content"]) for row in reversed(messages) if row["role"] == "tool"),
            None,
        )
        if "plan_skeleton" in names:
            return reply("plan_skeleton", skeleton_for(initial))
        if names == {"initial_precheck"}:
            assert body["reasoning_effort"] == "low"
            return reply("initial_precheck", {"reason": "无问题", "suggestions": []})
        if names == {"revision_patch"}:
            phases.append("child")
            assert body["reasoning_effort"] == ("high" if followup == "invalid_time" else "low")
            assert {stop["day"] for stop in prompt["assigned_stops"]} == {2}
            assert {stop["day"] for stop in prompt["other_days"]} == {1}
            child_started.set()
            await asyncio.wait_for(main_worked.wait(), 2)
            assert set(prompt["evidence"]) == set(prompt["task"]["evidence_ids"])
            assert selected["day2"] in prompt["evidence"]
            assert selected["day1"] not in prompt["evidence"]
            assert all(
                "duration_minutes" not in row["preview"] for row in prompt["evidence_catalog"]
            )
            if followup == "existing" and selected["extra"] not in prompt["evidence"]:
                return reply(
                    "revision_patch",
                    {
                        "days": [],
                        "reason": "需要补资料",
                        "missing_evidence_ids": [selected["extra"]],
                    },
                )
            if followup == "external":
                return reply(
                    "revision_patch",
                    {
                        "days": [],
                        "reason": "需要步行对照",
                        "query_requests": [selected["query"]],
                    },
                )
            day = 1 if followup == "invalid_scope" else 2
            proposed = deepcopy(replacement(final, day))
            if followup == "invalid_time":
                proposed["stops"][0]["start_time"] = "09:04"
            return reply("revision_patch", {"days": [proposed], "reason": "补齐时刻"})

        if prompt["task"] == "first_draft":
            return reply("draft_proposal", packet(initial, queries=[]))
        assert "assign_revision" in names and body["reasoning_effort"] == "high"
        assert "route_table" not in prompt and "evidence_results" not in prompt
        if prompt["revision_evidence_followup"]:
            assert followup == "external"
            phases.append("fresh_evidence")
            assert prompt["revision_evidence_followup"][0]["days"] == [2]
            assert any(
                item["preview"].get("query", {}).get("transport") == "walking"
                for item in prompt["evidence_catalog"]
            )
            return reply("draft_proposal", phase_packet(prompt, final, queries=[]))
        if tool_output is None:
            if "review" in phases and followup == "invalid_time":
                phases.append("hard_check_repair")
                assert prompt["revision_days"] == [2]
                assert any(row["code"] == "connection" for row in prompt["validation_issues"])
                return reply("draft_proposal", phase_packet(prompt, final, queries=[]))
            phases.append("dispatch")
            assert prompt["revision_days"] == [1, 2]
            route_refs = {
                row["preview"]["day"]: row["id"]
                for row in prompt["evidence_catalog"]
                if row["id"].startswith("route_table:")
            }
            selected.update(day1=route_refs[1], day2=route_refs[2], extra="known_places:1")
            selected["query"] = {
                "kind": "route",
                "origin_id": "o",
                "destination_id": "p1",
                "transport": "walking",
                "reason": "核对第二天步行时间",
            }
            if followup == "none":
                return reply("read_revision_evidence", {"evidence_ids": [selected["day2"]]})
        if tool_output is None or "records" in tool_output:
            if tool_output:
                assert set(tool_output["records"]) == {selected["day2"]}
                assert tool_output["records"][selected["day2"]]["duration_minutes"] == 5
                assert not tool_output["unknown_ids"]
            return reply(
                "assign_revision",
                {
                    "task": {
                        "days": [2],
                        "objective": "修复第二天首站时间",
                        "preserve": ["原景点"],
                        "effort": "high" if followup == "invalid_time" else "low",
                        "evidence_ids": [selected["day2"]],
                    }
                },
                2,
            )
        if tool_output["status"] == "started":
            await asyncio.wait_for(child_started.wait(), 2)
            phases.append("main")
            main_worked.set()
            return reply(
                "collect_revision_proposals",
                {
                    "direct_patch": {"days": [replacement(final, 1)]},
                },
                len(phases) + 2,
            )
        assert tool_output["status"] == "review", tool_output
        phases.append("review")
        report = tool_output["tasks"]["task-1"]
        assert tool_output["draft"]["stops"][0]["reason"] == final["stops"][0]["reason"]
        if followup == "existing" and report["status"] == "needs_evidence":
            assert report["missing_evidence_ids"] == [selected["extra"]]
            return reply(
                "retry_revision",
                {
                    "task_id": "task-1",
                    "evidence_ids": [selected["extra"]],
                },
                len(phases) + 2,
            )
        response = packet(final, queries=[])
        response.pop("draft")
        response["patch"] = {"days": []}
        if followup == "external":
            assert report["status"] == "needs_evidence"
            response["query_requests"] = report["query_requests"]
        elif followup == "invalid_scope":
            assert report["status"] == "invalid_child_scope"
            response["patch"]["days"] = [replacement(final, 2)]
        else:
            assert report["status"] == "proposed"
            assert tool_output["draft"]["stops"][1]["reason"] == final["stops"][1]["reason"]
        response["revision_batch_id"] = tool_output["revision_batch_id"]
        return reply("draft_proposal", response, len(phases) + 2)

    settings = configured().model_copy(
        update={"assisted_planning": True, "evidence_first": True, "max_requests": 18}
    )
    result = await run_plan(
        requirements(days=2, strict_preferences=["start_time"]),
        "deepseek",
        settings,
        transport=httpx2.MockTransport(provider),
    )
    assert result["outcome"] == "ready", (result["error"], result["issues"], phases)
    assert result["itinerary"] == final
    assert phases[:4] == ["dispatch", "child", "main", "review"]
    assert phases.count("child") == (2 if followup == "existing" else 1)
    assert ("fresh_evidence" in phases) == (followup == "external")
    assert ("hard_check_repair" in phases) == (followup == "invalid_time")
    assert any(row["event"] == "revision_batch_reviewed" for row in result["trace"])
    assert [
        row["effort"]
        for row in result["usage_observation"]["model_calls"]
        if row["role"] == "revision_child"
    ] == ["high" if followup == "invalid_time" else "low"] * phases.count("child")


async def test_automatic_precheck_keeps_low_when_planner_also_requests_high():
    draft = itinerary()
    calls = set()
    both_started = asyncio.Event()
    active = {
        "role": "constraint",
        "days": [1],
        "place_ids": ["p0"],
        "focus": "notes",
        "question": "核对首站备注是否声称已预约。",
        "effort": "high",
        "parallel_work": "核对其他站点的路线和衔接",
        "decision_point": "revision",
    }

    async def provider(request):
        if request.url.host != "api.deepseek.com":
            return map_response(request)
        body = json.loads(request.content)
        (tool,) = tool_names(body)
        if tool == "plan_skeleton":
            return reply(tool, skeleton_for(draft))
        if tool == "draft_proposal":
            return reply(tool, packet(draft, queries=[]) | {"assist_requests": [active]})
        assert tool in {"initial_precheck", "constraint_advice"}
        assert body["reasoning_effort"] == ("low" if tool == "initial_precheck" else "high")
        calls.add(tool)
        if len(calls) == 2:
            both_started.set()
        await both_started.wait()
        if tool == "initial_precheck":
            return reply(tool, {"reason": "无问题", "suggestions": []})
        return reply(tool, {"reason": "无问题", "suggestion": None})

    settings = configured().model_copy(
        update={"assisted_planning": True, "evidence_first": True, "max_requests": 12}
    )
    result = await asyncio.wait_for(
        run_plan(requirements(), "deepseek", settings, transport=httpx2.MockTransport(provider)),
        4,
    )
    assert result["outcome"] == "ready"
    starts = [
        (event["stage"], event["effort"])
        for event in result["trace"]
        if event["event"] == "assist_start" and event["role"] == "constraint"
    ]
    assert starts == [("initial_precheck", "low"), ("assist", "high")]
