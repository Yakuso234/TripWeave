"""Exercise assisted planning through the real graph and synthetic provider HTTP."""

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace

import httpx2
import pytest
from draft_helpers import packet, phase_packet, reply
from test_evidence_first_workflow import skeleton_for
from test_planning_workflow import itinerary, map_response, requirements, tool_names
from test_real_planner import configured, poi

from tripweave.draft_contracts import SkeletonProposal
from tripweave.planning_assist import Advice, AssistRequest, AssistSession
from tripweave.real_planner import run_plan
from tripweave.settings import Settings


def task(role="experience", effort=None, focus="weather"):
    return {
        "role": role,
        "focus": focus,
        "days": [1],
        "place_ids": ["p0"],
        "question": "核对第一天轻松程度与天气备选",
        **({"effort": effort} if effort is not None else {}),
    }


@pytest.mark.parametrize("case", ["exception", "physical_conflict", "user_decision"])
async def test_pacing_exceptions_and_user_decisions_in_assisted_graph(case):
    draft = itinerary()
    if case == "physical_conflict":
        draft["stops"][0]["transfer"] = {
            "departure_time": "09:58",
            "arrival_time": "10:00",
        }
    planner_calls = []

    def provider(request):
        if request.url.host != "api.deepseek.com":
            return map_response(request)
        body = json.loads(request.content)
        if "constraint_advice" in tool_names(body):
            return reply("constraint_advice", {"reason": "无额外意见", "suggestion": None})
        for stage in ("initial_precheck", "final_precheck"):
            if stage in tool_names(body):
                return reply(stage, {"reason": "已核对", "suggestions": []})
        prompt = json.loads(body["messages"][-1]["content"])
        planner_calls.append(prompt)
        output = phase_packet(prompt, draft)
        if case != "user_decision":
            output["pacing_exception_proposals"] = [
                {"day": 1, "limit_field": "max_transport_minutes", "reason": "保留用户选择的站点"}
            ]
        elif any(issue["code"] == "max_transport_minutes" for issue in prompt["validation_issues"]):
            output["user_decision_request"] = {
                "day": 1,
                "issue_code": "max_transport_minutes",
                "question": "是否允许第1天增加交通时间？",
                "options": ["保留原站点并提高交通限额", "保留上限并改选附近景点"],
            }
        return reply("draft_proposal", output)

    result = await run_plan(
        requirements(max_transport_minutes=3, strict_preferences=["max_transport_minutes"]),
        "deepseek",
        configured().model_copy(update={"assisted_planning": True, "evidence_first": False}),
        transport=httpx2.MockTransport(provider),
    )
    if case == "exception":
        assert result["outcome"] == "ready", result["issues"]
        assert result["issues"] == []
        [exception] = result["constraint_exceptions"]
        assert (exception["actual"], exception["limit"], exception["excess"]) == (5, 3, 2)
        assert exception["reason"] == "保留用户选择的站点"
    elif case == "physical_conflict":
        assert result["status"] == "conflict" and result["itinerary"] is None
        assert result["constraint_exceptions"] == []
        assert any(issue["code"] == "transfer_duration" for issue in result["issues"])
    else:
        assert result["outcome"] == "needs_user_decision"
        assert result["draft"]["stops"] and result["itinerary"] is None
        assert result["user_decision"]["issue_code"] == "max_transport_minutes"
        assert any(
            issue["code"] == "max_transport_minutes"
            for issue in planner_calls[-1]["validation_issues"]
        )


@pytest.mark.parametrize("decision", ["adopt", "decline"])
async def test_advisors_overlap_route_queries_and_planner_decides_once(decision, monkeypatch):
    original = itinerary()
    revised = deepcopy(original)
    revised["stops"][0]["place_id"] = "indoor"
    phases = []
    route_window = asyncio.Event()
    ready = {role: asyncio.Event() for role in ("experience", "constraint")}
    original_run = AssistSession.run

    async def notify_when_ready(session, request, *args):
        result = await original_run(session, request, *args)
        ready[request.role].set()
        return result

    monkeypatch.setattr(AssistSession, "run", notify_when_ready)

    async def provider(request):
        if "/place/around" in request.url.path:
            assert request.url.params["types"] == "110000|140000"
            place = poi("indoor", "附近展馆")
            place.update(citycode="021", cityname="上海市")
            return httpx2.Response(200, json={"status": "1", "pois": [place]})
        if request.url.host != "api.deepseek.com":
            if "/direction/" in request.url.path and not route_window.is_set():
                route_window.set()
                await asyncio.wait_for(
                    asyncio.gather(*(event.wait() for event in ready.values())), 2
                )
            return map_response(request)
        body = json.loads(request.content)
        names = tool_names(body)
        if "plan_skeleton" in names:
            phases.append("skeleton")
            assert body["model"] == "deepseek-v4-pro"
            return reply(
                "plan_skeleton",
                skeleton_for(original)
                | {
                    "assist_requests": [task(), task("constraint", "high", "luggage")],
                },
            )
        if "experience_advice" in names:
            assert body["reasoning_effort"] == "high" and body["model"] == "deepseek-flash"
            await asyncio.wait_for(route_window.wait(), 1)
            tool_reply = next((m for m in body["messages"] if m["role"] == "tool"), None)
            if tool_reply is None:
                phases.append("experience")
                assert {"route", "weather", "public_information", "nearby_candidates"} <= names
                return reply(
                    "nearby_candidates",
                    {
                        "anchor_id": "p0",
                        "category": "attraction",
                        "keywords": "展馆",
                    },
                )
            evidence = json.loads(tool_reply["content"])
            ref = evidence["evidence_ref"]
            assert evidence["result"]["options"][0]["id"] == "indoor"
            return reply(
                "experience_advice",
                {
                    "reason": "附近室内备选可减少户外暴露",
                    "suggestion": {
                        "action": "replace",
                        "targets": [{"day": 1, "place_id": "p0"}],
                        "alternatives": [{"day": 1, "place_id": "indoor"}],
                        "user_basis": "博物馆兴趣",
                        "change": "换到附近展馆",
                        "benefit": "保留室内体验",
                        "tradeoff": "少看原可选景观",
                        "evidence_refs": [ref],
                        "prerequisites": ["待确认当天开放"],
                    },
                },
                number=2,
            )
        if "constraint_advice" in names:
            phases.append("constraint")
            assert names == {"constraint_advice"}
            assert body["reasoning_effort"] == "high" and body["model"] == "deepseek-v4-pro"
            await asyncio.wait_for(route_window.wait(), 1)
            return reply("constraint_advice", {"reason": "无跨天行李依赖"})
        if names in ({"initial_precheck"}, {"final_precheck"}):
            tool = next(iter(names))
            phases.append(tool)
            assert body["reasoning_effort"] == "low"
            return reply(tool, {"reason": "未发现问题", "suggestions": []})
        assert names == {"draft_proposal"}
        phases.append("timed")
        prompt = json.loads(body["messages"][-1]["content"])
        (suggestion,) = prompt["assist_suggestions"]
        assert suggestion["prerequisites"] == ["待确认当天开放"]
        assert suggestion["snapshot"]
        result = revised if decision == "adopt" else original
        return reply(
            "draft_proposal",
            packet(result, queries=[])
            | {
                "assist_decisions": [
                    {
                        "suggestion_id": suggestion["suggestion_id"],
                        "action": decision,
                        "reason": "比较原站与备选后决定",
                    }
                ],
            },
        )

    settings = configured().model_copy(
        update={
            "assisted_planning": True,
            "evidence_first": True,
            "planner_model": "deepseek-v4-pro",
            "experience_model": "deepseek-flash",
            "max_requests": None,
        }
    )
    result = await run_plan(
        requirements(), "deepseek", settings, transport=httpx2.MockTransport(provider)
    )
    assert result["outcome"] == "ready", (result["error"], result["issues"], result["trace"])
    assert sorted(phases) == [
        "constraint",
        "experience",
        "final_precheck",
        "initial_precheck",
        "skeleton",
        "timed",
    ]
    assert result["review"] is None
    assert result["itinerary"] == (revised if decision == "adopt" else original)
    (suggestion,) = result["assist_suggestions"]
    assert suggestion["status"] == ("adopted" if decision == "adopt" else "declined")
    assert suggestion.get("applied_to_final", False) == (decision == "adopt")


async def test_late_advice_does_not_create_an_extra_request_or_delay_delivery():
    assert Settings(_env_file=None).assisted_planning
    original = itinerary()
    advisor_started = asyncio.Event()
    advisor_cancelled = asyncio.Event()
    calls = []

    async def provider(request):
        if request.url.host != "api.deepseek.com":
            if "/direction/" in request.url.path:
                await asyncio.wait_for(advisor_started.wait(), 1)
            return map_response(request)
        body = json.loads(request.content)
        names = tool_names(body)
        if "plan_skeleton" in names:
            calls.append("skeleton")
            return reply("plan_skeleton", skeleton_for(original) | {"assist_requests": [task()]})
        if "experience_advice" in names:
            calls.append("experience")
            advisor_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                advisor_cancelled.set()
        if names in ({"initial_precheck"}, {"final_precheck"}):
            tool = next(iter(names))
            calls.append(tool)
            return reply(tool, {"reason": "未发现问题", "suggestions": []})
        assert names == {"draft_proposal"}
        calls.append("draft")
        prompt = json.loads(body["messages"][-1]["content"])
        assert "assist_suggestions" not in prompt
        return reply("draft_proposal", packet(original, queries=[]))

    settings = configured().model_copy(update={"assisted_planning": True, "evidence_first": True})
    result = await asyncio.wait_for(
        run_plan(requirements(), "deepseek", settings, transport=httpx2.MockTransport(provider)), 3
    )
    assert result["outcome"] == "ready" and result["review"] is None, (
        result["error"],
        result["issues"],
        result["trace"],
        calls,
    )
    assert advisor_cancelled.is_set() and calls[:3] == ["skeleton", "experience", "draft"]
    assert sorted(calls[3:]) == ["final_precheck", "initial_precheck"]
    assert any(event["event"] == "assist_expired" for event in result["trace"])


async def test_assisted_delivery_still_requires_program_timing_checks():
    original = itinerary(days=2)
    broken = deepcopy(original)
    broken["stops"][0]["start_time"] = "09:03"
    phases = []

    def provider(request):
        if request.url.host != "api.deepseek.com":
            return map_response(request)
        body = json.loads(request.content)
        names = tool_names(body)
        prompt = json.loads(body["messages"][-1]["content"])
        if names == {"plan_skeleton"}:
            return reply("plan_skeleton", skeleton_for(original))
        if names == {"initial_precheck"}:
            phases.append("initial_precheck")
            assert body["reasoning_effort"] == "low"
            assert prompt["draft"]["stops"][0]["start_time"] == "09:03"
            return reply(
                "initial_precheck",
                {
                    "reason": "指出草稿信息缺口",
                    "suggestions": [
                        {
                            "action": "adjust",
                            "targets": [{"day": 1, "place_id": "p0"}],
                            "user_basis": "确保从出发点能按时抵达",
                            "change": "推迟首站时刻",
                            "benefit": "留足交通时间",
                            "tradeoff": "稍晚抵达",
                            "evidence_refs": ["draft"],
                        }
                    ],
                },
            )
        if names == {"final_precheck"}:
            phases.append("final_precheck")
            assert body["reasoning_effort"] == "low"
            assert prompt["task"]["days"] == [1, 2]
            assert prompt["task"]["place_ids"] == ["p0", "p1"]
            assert prompt["draft"]["stops"][0]["start_time"] == "10:00"
            return reply(
                "final_precheck",
                {
                    "reason": "完整行程复查",
                    "suggestions": [
                        {
                            "action": "adjust",
                            "targets": [{"day": 2, "place_id": "p1"}],
                            "user_basis": "软偏好",
                            "change": "可考虑午后增加休息",
                            "benefit": "节奏更宽松",
                            "tradeoff": "压缩自由时间",
                            "evidence_refs": ["requirements"],
                        }
                    ],
                },
            )
        assert names == {"draft_proposal"}
        phases.append(prompt["task"])
        if prompt["task"] == "first_draft":
            return reply("draft_proposal", packet(broken, queries=[]))
        (issue,) = prompt["validation_issues"]
        assert issue["code"] == "connection"
        assert prompt["revision_days"] == [1]
        assert prompt["assist_suggestions"][0]["stage"] == "initial_precheck"
        return reply("draft_proposal", phase_packet(prompt, original, queries=[]))

    settings = configured().model_copy(update={"assisted_planning": True, "evidence_first": True})
    result = await run_plan(
        requirements(days=2, strict_preferences=["start_time"]),
        "deepseek",
        settings,
        transport=httpx2.MockTransport(provider),
    )
    assert result["outcome"] == "ready", (result["error"], result["issues"])
    assert result["review"] is None and result["itinerary"] == original
    assert phases == ["first_draft", "initial_precheck", "revision", "final_precheck"]
    assert result["assist_suggestions"][-1]["status"] == "final_observation"
    assert next(
        i
        for i, row in enumerate(result["trace"])
        if row.get("stage") == "final_precheck" and row["event"] == "assist_complete"
    ) < next(i for i, row in enumerate(result["trace"]) if row["event"] == "validation")


def test_declined_suggestion_reopens_only_when_relevant_facts_change():
    req = requirements(days=2)
    session = AssistSession({}, Settings(_env_file=None), req, None, None, [])
    snapshot = SkeletonProposal.model_validate(skeleton_for(itinerary(days=2)))
    request = AssistRequest.model_validate(task())
    advice = Advice(
        action="replace",
        targets=[{"day": 1, "place_id": "p0"}],
        alternatives=[{"day": 1, "place_id": "indoor"}],
        user_basis="室内游览",
        change="改同区室内展馆",
        benefit="避雨",
        tradeoff="少看户外景点",
        evidence_refs=["requirements"],
    )
    evidence = {"requirements": req.model_dump(mode="json")}
    context = {
        "facts": [],
        "weather": {"days": [{"day": 1, "dayweather": "小雨"}]},
        "routes": [],
        "revision_request": None,
        "evidence": evidence,
    }
    executor = SimpleNamespace(_known=lambda pid: pid in {"p0", "indoor"})
    for current, refs, reason in (
        (evidence, ["typo"], "unknown_evidence_ref"),
        ({}, ["requirements"], "evidence_not_in_current_snapshot"),
        ({"requirements": {"days": 3}}, ["requirements"], "evidence_changed"),
    ):
        submitted = advice.model_copy(update={"evidence_refs": refs})
        assert (
            session.validate(
                submitted,
                request,
                snapshot,
                {**context, "evidence": current},
                executor,
                evidence,
                "v1",
            )
            is None
        )
        assert session.trace[-1]["event"] == "assist_rejected"
        assert session.trace[-1]["reason"] == reason
    assert not session.history
    first = session.validate(advice, request, snapshot, context, executor, evidence, "v1")
    assert first is not None
    first["status"] = "declined"
    context["facts"].append({"day": 2, "place_id": "p1", "field": "opening_hours"})
    assert session.validate(advice, request, snapshot, context, executor, evidence, "v2") is None
    assert session.trace[-1]["reason"] == "duplicate_suggestion"
    context["weather"]["days"][0]["dayweather"] = "大雨"
    new = session.validate(advice, request, snapshot, context, executor, evidence, "v3")
    assert new["suggestion_id"] == first["suggestion_id"]
    assert new["basis"] != first["basis"]


async def test_planner_can_request_the_same_constraint_check_again():
    req = requirements()
    session = AssistSession({}, Settings(_env_file=None), req, None, None, [])
    snapshot = SkeletonProposal.model_validate(skeleton_for(itinerary()))
    request = AssistRequest.model_validate(task("constraint", focus="notes"))
    finished = []

    async def complete(*_):
        finished.append(True)

    session.run = complete
    for _ in range(2):
        session.launch([request], snapshot, {}, None, None)
        await asyncio.gather(*session.tasks)
        await session.close()

    assert len(finished) == 2
