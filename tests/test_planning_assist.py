"""Exercise assisted planning through the real graph and synthetic provider HTTP."""

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import httpx2
import pytest
from draft_helpers import packet, phase_packet, reply
from test_evidence_first_workflow import skeleton_for
from test_planning_workflow import itinerary, map_response, requirements, tool_names
from test_real_planner import configured, poi

from tripweave.domain import Itinerary
from tripweave.draft_contracts import SkeletonProposal, UserDecisionRequest, issue_reference
from tripweave.planning_assist import (
    Advice,
    AdviceReport,
    AssistRequest,
    AssistSession,
    advice_applied,
)
from tripweave.real_planner import run_plan
from tripweave.settings import Settings
from tripweave.storage import Store, StoreError


def task(role="experience", effort=None, focus="weather", decision_point="first_draft"):
    return {
        "role": role,
        "focus": focus,
        "days": [1],
        "place_ids": ["p0"],
        "question": "核对第一天轻松程度与天气备选",
        "parallel_work": "查询另一段路线，保留原有固定预约",
        "decision_point": decision_point,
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
        if "initial_precheck" in tool_names(body):
            return reply("initial_precheck", {"reason": "已核对", "suggestions": []})
        prompt = json.loads(body["messages"][-1]["content"])
        if "semantic_check_report" in tool_names(body):
            [item] = prompt["cases"]
            assert item["kind"] == "user_pause"
            return reply(
                "semantic_check_report",
                {
                    "reports": [
                        {
                            "case_id": item["id"],
                            "assessment": "supported",
                            "reason": "交通上限和原站点需由用户取舍",
                            "evidence_refs": ["issue"],
                        }
                    ]
                },
            )
        planner_calls.append(prompt)
        output = phase_packet(prompt, draft)
        if case != "user_decision":
            output["pacing_exception_proposals"] = [
                {"day": 1, "limit_field": "max_transport_minutes", "reason": "保留用户选择的站点"}
            ]
        elif locked_issue := next(
            (
                issue
                for issue in prompt["validation_issues"]
                if issue["code"] == "max_transport_minutes"
            ),
            None,
        ):
            output["user_decision_request"] = {
                "day": 1,
                "issue_id": locked_issue["issue_id"],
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
        assert result["semantic_checks"][0]["kind"] == "user_pause"
        assert any(
            issue["code"] == "max_transport_minutes"
            for issue in planner_calls[-1]["validation_issues"]
        )


@pytest.mark.parametrize("restore_required", [True, False])
async def test_checker_opinion_goes_to_planner_and_replacement_needs_confirmation(
    tmp_path, restore_required
):
    original = itinerary()
    fallback = deepcopy(original)
    fallback["stops"][0]["place_id"] = "p1"
    proposal = {
        "original_place_id": "p0",
        "replacement_place_id": "p1",
        "day": 1,
        "reason": "用户要求的第一站暂时无法按当前行程保留。",
    }
    checks, decisions = [], []

    def provider(request):
        if request.url.host != "api.deepseek.com":
            return map_response(request)
        body = json.loads(request.content)
        (tool,) = tool_names(body)
        prompt = json.loads(body["messages"][-1]["content"])
        if tool == "initial_precheck":
            return reply(tool, {"reason": "预检完成", "suggestions": []})
        if tool == "semantic_check_report":
            [case] = prompt["cases"]
            checks.append(case["kind"])
            assert case["context"]["evidence"]["proposed_replacement"]["original_place_id"] == "p0"
            return reply(
                tool,
                {
                    "reports": [
                        {
                            "case_id": case["id"],
                            "assessment": "unsupported",
                            "reason": "尚有保留原站的可能",
                            "suggestion": "用已查路线尝试保留原站。",
                            "evidence_refs": ["proposed_replacement", "routes"],
                        }
                    ]
                },
            )
        assert tool == "draft_proposal"
        findings = prompt.get("check_findings")
        chosen = original if findings and restore_required else fallback
        output = phase_packet(prompt, chosen)
        if chosen is fallback:
            output["required_visit_exceptions"] = [proposal]
        if findings:
            decisions.append(findings[0]["assessment"])
            output["check_decision_reason"] = "由排程根据试排结果决定"
        return reply(tool, output)

    req = requirements(selected_attractions=[{"id": "p0", "name": "接口景点0"}])
    result = await run_plan(
        req,
        "deepseek",
        configured().model_copy(update={"assisted_planning": True, "evidence_first": False}),
        transport=httpx2.MockTransport(provider),
    )
    assert result["outcome"] == "ready", (result["error"], result["issues"])
    assert checks == ["must_visit_replacement"] and decisions == ["unsupported"]
    assert result["semantic_checks"][0]["planner_decision_reason"] == "由排程根据试排结果决定"
    if restore_required:
        assert result["constraint_exceptions"] == []
        assert result["itinerary"] == original
    else:
        [exception] = result["constraint_exceptions"]
        assert exception["type"] == "required_visit" and exception["replacement_place_id"] == "p1"
        store = Store(str(tmp_path / "visit-exception.db"))
        try:
            store.initialize()
            trip = store.create_trip(req.model_dump(mode="json"))
            candidate = store.add_candidate(
                {
                    **result,
                    "id": uuid4().hex,
                    "trip_id": trip["id"],
                    "mode": "deepseek",
                    "requirements_revision": trip["requirements_revision"],
                    "base_version": trip["accepted_version"],
                }
            )
            with pytest.raises(StoreError, match="确认接受"):
                store.accept_candidate(trip["id"], candidate["id"])
            accepted = store.accept_candidate(trip["id"], candidate["id"], confirm_exceptions=True)
            assert accepted["accepted_plan"]["id"] == candidate["id"]
            assert accepted["requirements"]["selected_attractions"][0]["id"] == "p0"
        finally:
            store.dispose()


def test_pause_request_is_bound_to_the_current_leg_and_shortfall():
    leg = {
        "category": "draft_error",
        "code": "connection",
        "day": 2,
        "stop_number": 3,
        "origin_id": "h",
        "destination_id": "p0",
        "shortfall_minutes": 15,
    }
    decision = UserDecisionRequest(
        day=2,
        issue_id=issue_reference(leg),
        issue_code="connection",
        question="是否改入场时间？",
        options=["提前出发", "改入场时间"],
    )
    assert decision.matches([leg])
    assert not decision.matches([{**leg, "origin_id": "p1", "destination_id": "p2"}])
    assert not decision.matches([{**leg, "shortfall_minutes": 4}])


async def test_checker_flags_station_activity_and_planner_can_reclassify_it():
    draft = itinerary()
    draft["stops"].insert(
        0,
        {
            **draft["stops"][0],
            "place_id": "o",
            "start_time": "09:00",
            "end_time": "09:20",
            "reason": "在出站口集合",
        },
    )
    revised = deepcopy(draft)
    revised["stops"][0]["kind"] = "transit"

    def provider(request):
        if request.url.host != "api.deepseek.com":
            return map_response(request)
        body = json.loads(request.content)
        (tool,) = tool_names(body)
        prompt = json.loads(body["messages"][-1]["content"])
        if tool == "initial_precheck":
            return reply(tool, {"reason": "预检完成", "suggestions": []})
        if tool == "semantic_check_report":
            [case] = prompt["cases"]
            assert case["kind"] == "ambiguous_place_purpose"
            return reply(
                tool,
                {
                    "reports": [
                        {
                            "case_id": case["id"],
                            "assessment": "unsupported",
                            "reason": "集合没有参观内容",
                            "suggestion": "将首站改为集合或换乘。",
                            "evidence_refs": ["stop"],
                        }
                    ]
                },
            )
        assert tool == "draft_proposal"
        if prompt.get("check_findings"):
            return reply(
                tool,
                phase_packet(prompt, revised)
                | {
                    "check_decision_reason": "同意将集合单独计时",
                },
            )
        return reply(tool, phase_packet(prompt, draft))

    result = await run_plan(
        requirements(),
        "deepseek",
        configured().model_copy(update={"assisted_planning": True, "evidence_first": False}),
        transport=httpx2.MockTransport(provider),
    )
    assert result["outcome"] == "ready", (result["error"], result["issues"])
    assert result["itinerary"] == revised
    metrics = result["daily_metrics"][0]
    assert (
        metrics["attraction_count"],
        metrics["sightseeing_minutes"],
        metrics["transport_minutes"],
    ) == (1, 60, 5)
    assert len(result["semantic_checks"]) == 1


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
            instructions = " ".join(
                row["content"] for row in body["messages"] if row["role"] == "system"
            )
            assert "只能原地等" in instructions
            assert "凭现有证据马上能解决" in instructions
            assert "first_draft" in instructions and "parallel_work" in instructions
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
        if names == {"initial_precheck"}:
            phases.append("initial_precheck")
            assert body["reasoning_effort"] == "low"
            return reply("initial_precheck", {"reason": "未发现问题", "suggestions": []})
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
    assert sorted(phase for phase in phases if phase != "initial_precheck") == [
        "constraint",
        "experience",
        "skeleton",
        "timed",
    ]
    assert phases.count("initial_precheck") <= 1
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
        if names == {"initial_precheck"}:
            calls.append("initial_precheck")
            return reply("initial_precheck", {"reason": "未发现问题", "suggestions": []})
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
    assert calls[3:] in ([], ["initial_precheck"])
    assert any(
        event["event"] in {"assist_expired", "assist_rejected"}
        and event.get("role") == "experience"
        for event in result["trace"]
    )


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
        assert "draft_proposal" in names
        phases.append(prompt["task"])
        if prompt["task"] == "first_draft":
            assert names == {"draft_proposal"}
            return reply("draft_proposal", packet(broken, queries=[]))
        assert "assign_revision" in names
        assert body["reasoning_effort"] == "high"
        (issue,) = prompt["validation_issues"]
        assert issue["code"] == "connection"
        assert prompt["revision_days"] == [1]
        assert all(
            row["stage"] == "initial_precheck" for row in prompt.get("assist_suggestions", [])
        )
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
    assert [phase for phase in phases if phase != "initial_precheck"] == ["first_draft", "revision"]
    assert phases.count("initial_precheck") <= 1
    assert all(row["stage"] == "initial_precheck" for row in result["assist_suggestions"])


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


@pytest.mark.parametrize("role", ["experience", "constraint"])
async def test_only_identical_advisor_requests_are_deduplicated(role):
    req = requirements()
    session = AssistSession({}, Settings(_env_file=None), req, None, None, [])
    snapshot = SkeletonProposal.model_validate(skeleton_for(itinerary()))
    request = AssistRequest.model_validate(task(role, focus="notes"))
    finished = []

    async def complete(*_):
        finished.append(True)

    session.run = complete
    context = {"evidence": {}}
    session.launch([request], snapshot, context, None, None)
    repeated = request.model_copy(update={"question": "再次核对相同站点的说明"})
    session.launch([request], snapshot, context, None, None)
    assert len(session.tasks) == 1
    assert session.trace[-1]["reason"] == "duplicate_request"
    session.launch([repeated], snapshot, context, None, None)
    assert len(session.tasks) == 2
    await asyncio.gather(*session.tasks)
    await session.close()
    assert finished == [True, True]


@pytest.mark.parametrize("decision_point", [None, "revision", "first_draft"])
async def test_active_advisor_checks_stage_without_judging_parallel_work(decision_point):
    session = AssistSession({}, Settings(_env_file=None), requirements(), None, None, [])
    snapshot = SkeletonProposal.model_validate(skeleton_for(itinerary()))
    request = AssistRequest.model_validate(
        task() | {"parallel_work": None, "decision_point": decision_point}
    )

    session.launch([request], snapshot, {"evidence": {}}, None, None)
    try:
        if decision_point == "first_draft":
            assert len(session.tasks) == 1
        else:
            assert not session.tasks
            assert session.trace[-1]["reason"] == "decision_point_mismatch"
    finally:
        await session.close()


@pytest.mark.parametrize(
    "change",
    [
        "new_evidence",
        "unrelated_day_changed",
        "related_evidence_changed",
        "draft_changed",
        "decision_reached",
    ],
)
async def test_pending_advice_waits_for_next_window_only_while_current(change):
    req = requirements(days=2)
    session = AssistSession({}, Settings(_env_file=None), req, None, None, [])
    snapshot = Itinerary.model_validate(itinerary(days=2))
    request = AssistRequest.model_validate(
        task("constraint", focus="route", decision_point="revision")
    )
    route = {"day": 1, "origin_id": "o", "destination_id": "p0", "duration_minutes": 5}
    evidence = {"route-first": route}
    context = {
        "facts": [],
        "weather": {},
        "routes": [route],
        "revision_request": None,
        "evidence": evidence,
    }
    executor = SimpleNamespace(_known=lambda pid: pid == "p0")
    started, can_finish = asyncio.Event(), asyncio.Event()

    async def complete(*_):
        started.set()
        await can_finish.wait()
        return AdviceReport(
            reason="给首站多留交通时间",
            suggestion=Advice(
                action="adjust",
                targets=[{"day": 1, "place_id": "p0"}],
                user_basis="确保按时到达",
                change="推迟首站时刻",
                benefit="留足交通时间",
                tradeoff="稍晚抵达",
                evidence_refs=["route-first"],
            ),
        ), evidence

    session.run = complete
    try:
        session.launch([request], snapshot, context, executor, None)
        await asyncio.wait_for(started.wait(), 1)
        (pending,) = session.tasks
        assert (
            await asyncio.wait_for(
                session.take(snapshot, context, executor, decision_point="first_draft"), 1
            )
            == []
        )
        assert pending in session.tasks and not pending.done()

        if change in {"new_evidence", "unrelated_day_changed"}:
            if change == "unrelated_day_changed":
                new_day = snapshot.stops[1].model_copy(update={"reason": "另一天的说明修改"})
                snapshot = snapshot.model_copy(update={"stops": [snapshot.stops[0], new_day]})
            context = {
                **context,
                "evidence": {
                    **evidence,
                    "fact-new": {
                        "place_id": "p0",
                        "day": 1,
                        "status": "found",
                    },
                },
            }
            can_finish.set()
            await pending
            assert (
                await session.take(snapshot, context, executor, decision_point="first_draft") == []
            )
            (suggestion,) = await session.take(
                snapshot, context, executor, decision_point="revision"
            )
            assert suggestion["evidence"] == evidence
            assert await session.take(snapshot, context, executor, decision_point="revision") == []
        else:
            if change == "related_evidence_changed":
                context = {**context, "evidence": {"route-now": {**route, "duration_minutes": 25}}}
                expected_reason = "evidence_changed"
            elif change == "draft_changed":
                changed = snapshot.stops[0].model_copy(update={"start_time": "10:15"})
                snapshot = snapshot.model_copy(update={"stops": [changed, snapshot.stops[1]]})
                expected_reason = "stale_snapshot"
            else:
                expected_reason = "decision_reached"
            assert (
                await asyncio.wait_for(
                    session.take(snapshot, context, executor, decision_point="revision"), 1
                )
                == []
            )
            assert not session.tasks
            assert session.trace[-1]["reason"] == expected_reason
            session.launch([request], snapshot, context, executor, None)
            assert not session.tasks
    finally:
        await session.close()
    if change in {"related_evidence_changed", "draft_changed", "decision_reached"}:
        assert pending.cancelled()


def test_correct_note_requires_removing_the_original_excerpt():
    original = itinerary()
    excerpt = "已用地铁路线 5 分钟"
    original["stops"][0]["reason"] = excerpt
    candidate = deepcopy(original)
    candidate["stops"][0]["reason"] = f"{excerpt}，请提前出发。"
    source = Itinerary.model_validate(original)
    advice = {
        "action": "correct_note",
        "targets": [{"day": 1, "place_id": "p0"}],
        "alternatives": [],
        "excerpt": excerpt,
    }
    assert not advice_applied(advice, source, Itinerary.model_validate(candidate))
    candidate["stops"][0]["reason"] = "已查步行路线 5 分钟。"
    assert advice_applied(advice, source, Itinerary.model_validate(candidate))
