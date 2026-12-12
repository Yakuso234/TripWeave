"""Exercise the default evidence-first graph through synthetic supplier HTTP."""

import json
from datetime import UTC, datetime, timedelta

import httpx2
import pytest
from draft_helpers import packet, phase_packet, reply, route_queries
from test_planning_research import fact, sources
from test_planning_workflow import gap, itinerary, map_response, requirements, search_plan_reply
from test_real_planner import configured

from tripweave.domain import Itinerary
from tripweave.real_planner import confirmed_closed_replacements, run_plan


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


def skeleton_for(plan):
    return {
        **skeleton(),
        "stops": [
            {
                **{key: stop[key] for key in ("day", "place_id", "kind")},
                "duration_minutes": 10,
                "rationale": stop["reason"],
            }
            for stop in plan["stops"]
        ],
    }


async def test_skeleton_compares_optional_route_before_timing():
    order = []
    alternative = itinerary()
    alternative["stops"][0]["place_id"] = "p1"
    query = {
        "kind": "route",
        "origin_id": "o",
        "destination_id": "p1",
        "transport": "walking",
        "purpose": "route_comparison",
        "reason": "第1天换到p1，比较出发点至首站的步行",
    }

    def provider(request):
        if request.url.host != "api.deepseek.com":
            if "/direction/" in request.url.path:
                is_alternative = request.url.params["destination"] == "121.472,31.23"
                order.append("alternative" if is_alternative else "baseline")
                return httpx2.Response(
                    200,
                    json={
                        "status": "1",
                        "route": {
                            "paths": [
                                {"duration": "300" if is_alternative else "1200", "distance": "500"}
                            ]
                        },
                    },
                )
            return map_response(request)
        body = json.loads(request.content)
        tool = body["tools"][0]["function"]["name"]
        prompt = json.loads(body["messages"][-1]["content"])
        order.append(tool)
        if tool == "plan_skeleton":
            return reply(tool, {**skeleton(), "query_requests": [query]})
        if tool == "draft_proposal":
            assert prompt["skeleton_routes"][0]["duration_minutes"] == 20
            result = next(
                item for item in prompt["evidence_results"] if item["query"].get("purpose")
            )
            assert result["query"] == query
            assert result["data"]["duration_minutes"] == 5
            return reply(tool, packet(alternative, queries=[]))
        assert tool == "review_report"
        return reply(tool, {"summary": "合成校验通过", "suggestions": []})

    result = await run_plan(
        requirements(transport="walking"),
        "deepseek",
        configured().model_copy(update={"evidence_first": True}),
        transport=httpx2.MockTransport(provider),
    )
    assert result["outcome"] == "ready", result["issues"]
    assert result["itinerary"] == alternative
    assert order == ["plan_skeleton", "baseline", "alternative", "draft_proposal", "review_report"]


@pytest.mark.parametrize("scenario", ["rain", "unavailable", "outside_forecast_window"])
async def test_weather_reaches_existing_planner_calls_by_trip_date(monkeypatch, scenario):
    monkeypatch.delenv("TRIPWEAVE_EVIDENCE_FIRST")
    today = (datetime.now(UTC) + timedelta(hours=8)).date()
    start = today + timedelta(days=14 if scenario == "outside_forecast_window" else 0)
    rainy_date = (today + timedelta(days=1)).isoformat()
    draft = itinerary(days=2)
    roles, weather_calls, reverse_calls = [], [], []

    def provider(request):
        if request.url.path.endswith("/geocode/regeo"):
            reverse_calls.append(request.url.params["location"])
            return httpx2.Response(
                200,
                json={
                    "status": "1",
                    "regeocode": {"addressComponent": {"adcode": "310101"}},
                },
            )
        if request.url.path.endswith("/weatherInfo"):
            weather_calls.append((request.url.params["city"], request.url.params["extensions"]))
            if scenario == "unavailable":
                return httpx2.Response(403)
            return httpx2.Response(
                200,
                json={
                    "status": "1",
                    "forecasts": [
                        {
                            "adcode": "310101",
                            "reporttime": f"{today.isoformat()} 08:00:00",
                            "casts": [
                                {
                                    "date": (today + timedelta(days=2)).isoformat(),
                                    "dayweather": "晴",
                                },
                                {"date": rainy_date, "dayweather": "小雨", "nightweather": "阴"},
                            ],
                        }
                    ],
                },
            )
        if request.url.host != "api.deepseek.com":
            response = map_response(request)
            body = response.json()
            for place in body.get("pois", []):
                place.update(adcode="" if scenario == "rain" else "310101", adname="黄浦区")
            return httpx2.Response(200, json=body)
        body = json.loads(request.content)
        tool = body["tools"][0]["function"]["name"]
        roles.append(tool)
        prompt = json.loads(body["messages"][-1]["content"])
        weather = prompt["queried_data"]["weather_forecast"]
        assert "室内" in json.dumps(body, ensure_ascii=False) and "天气" in json.dumps(
            body, ensure_ascii=False
        )
        if scenario == "rain":
            assert weather["status"] == "available"
            assert weather["days"] == [
                {"day": 2, "date": rainy_date, "dayweather": "小雨", "nightweather": "阴"}
            ]
            assert weather["missing_dates"] == [today.isoformat()]
        else:
            assert weather["status"] == scenario
            assert weather["days"] == []
        if tool == "plan_skeleton":
            return reply(tool, skeleton_for(draft))
        if tool == "review_report":
            return reply(tool, {"summary": "合成校验通过", "suggestions": []})
        return reply(tool, packet(draft, queries=[]))

    result = await run_plan(
        requirements(date=start.isoformat(), days=2),
        "deepseek",
        configured(),
        transport=httpx2.MockTransport(provider),
    )
    assert result["outcome"] == "ready", (result["error"], result["issues"])
    assert roles == ["plan_skeleton", "draft_proposal", "review_report"]
    assert len(reverse_calls) == int(scenario == "rain")
    assert weather_calls == ([] if scenario == "outside_forecast_window" else [("310101", "all")])
    assert result["weather_forecast"]["status"] == ("available" if scenario == "rain" else scenario)


@pytest.mark.parametrize("too_short", [False, True])
async def test_program_checks_missing_route_without_asking_the_model_for_queries(
    monkeypatch, too_short
):
    monkeypatch.delenv("TRIPWEAVE_EVIDENCE_FIRST")
    original = itinerary()
    original["stops"][0].update(place_id="p1", start_time="09:03" if too_short else "10:00")
    revised = itinerary()
    revised["stops"][0]["place_id"] = "p1"
    phases = []

    def provider(request):
        if request.url.host != "api.deepseek.com":
            return map_response(request)
        body = json.loads(request.content)
        tool = body["tools"][0]["function"]["name"]
        prompt = json.loads(body["messages"][-1]["content"])
        phases.append(tool)
        if tool == "plan_skeleton":
            return reply(tool, skeleton())
        if tool == "review_report":
            return reply(tool, {"summary": "合成校验通过", "suggestions": []})
        if prompt["task"] == "first_draft":
            return reply(tool, packet(original, queries=[]))
        assert prompt["revision_days"] == [1]
        (issue,) = prompt["validation_issues"]
        assert (issue["code"], issue["shortfall_minutes"]) == ("connection", 2)
        return reply(tool, phase_packet(prompt, revised, queries=[]))

    result = await run_plan(
        requirements(strict_preferences=["start_time"]),
        "deepseek",
        configured(),
        transport=httpx2.MockTransport(provider),
    )
    assert result["outcome"] == "ready", (result["error"], result["issues"])
    assert result["itinerary"] == (revised if too_short else original)
    assert phases == [
        "plan_skeleton",
        "draft_proposal",
        *(["draft_proposal"] if too_short else []),
        "review_report",
    ]
    (inferred,) = [
        item for item in result["query_log"] if item.get("requested_by") == "draft_route"
    ]
    assert (inferred["query"]["destination_id"], inferred["data"]["duration_minutes"]) == ("p1", 5)


async def test_closed_required_visit_can_use_the_third_choice_without_an_extra_revision():
    original = itinerary()
    revision = 0

    def provider(request):
        nonlocal revision
        if request.url.host != "api.deepseek.com":
            return map_response(request)
        if request.url.path.endswith("/tools/search"):
            return sources("2026-11-21当天闭馆，暂停对外开放。")
        body = json.loads(request.content)
        tool = body["tools"][0]["function"]["name"]
        prompt = json.loads(body["messages"][-1]["content"])
        if tool == "research_search_plan":
            return search_plan_reply(body)
        if tool == "research_report":
            place_id = prompt["tasks"][0]["place_id"]
            answer = (
                fact(value="当天闭馆", closed=True, windows=[])
                if place_id == "p0"
                else {"place_id": place_id, "day": 1, "field": "opening_hours", "status": "unknown"}
            )
            return reply(tool, {"facts": [answer]})
        if tool == "review_report":
            assert prompt["closed_visit_replacements"] == [
                {"original_place_id": "p0", "day": 1, "replacement_place_id": "p3"}
            ]
            return reply(tool, {"summary": "合成校验通过", "suggestions": []})
        if prompt["task"] == "first_draft":
            return reply(tool, packet(original, needs=gap()["needs"]))
        revision += 1
        assert "visit_replacements" not in prompt
        place_id = ("p1", "p2", "p3")[revision - 1]
        draft = itinerary()
        draft["stops"][0]["place_id"] = place_id
        needs = gap(place_id=place_id)["needs"] if revision <= 2 else []
        return reply(tool, phase_packet(prompt, draft, queries=route_queries(draft), needs=needs))

    result = await run_plan(
        requirements(must_visit=["接口景点0"]),
        "deepseek",
        configured().model_copy(update={"max_requests": None, "max_candidates": None}),
        transport=httpx2.MockTransport(provider),
    )
    assert result["outcome"] == "ready", (result["error"], result["issues"])
    assert result["itinerary"]["stops"][0]["place_id"] == "p3"
    assert revision == 3


async def test_multiple_optional_changes_need_no_replacement_mapping(monkeypatch):
    monkeypatch.delenv("TRIPWEAVE_EVIDENCE_FIRST")
    original = itinerary()
    original["stops"].append(
        {
            **original["stops"][0],
            "place_id": "p1",
            "start_time": "13:00",
            "end_time": "14:00",
        }
    )
    revised = {
        **original,
        "stops": [
            {**stop, "place_id": place}
            for stop, place in zip(original["stops"], ("p2", "p3"), strict=True)
        ],
    }
    revisions = []

    def provider(request):
        if request.url.host != "api.deepseek.com":
            return map_response(request)
        if request.url.path.endswith("/tools/search"):
            return sources("2026-11-21当天闭馆，暂停对外开放。")
        body = json.loads(request.content)
        tool = body["tools"][0]["function"]["name"]
        prompt = json.loads(body["messages"][-1]["content"])
        if tool == "plan_skeleton":
            return reply(tool, skeleton_for(original))
        if tool == "research_search_plan":
            return search_plan_reply(body)
        if tool == "research_report":
            return reply(tool, {"facts": [fact(value="当天闭馆", closed=True, windows=[])]})
        if tool == "review_report":
            assert prompt["draft"] == revised
            assert prompt["program_issues"] == []
            return reply(tool, {"summary": "合成校验通过", "suggestions": []})
        if prompt["task"] == "first_draft":
            return reply(tool, packet(original, queries=[], needs=gap()["needs"]))
        revisions.append(prompt["validation_issues"])
        return reply(tool, phase_packet(prompt, revised, queries=[]))

    result = await run_plan(
        requirements(),
        "deepseek",
        configured(),
        transport=httpx2.MockTransport(provider),
    )
    assert result["outcome"] == "ready", (result["error"], result["issues"])
    assert len(revisions) == 1
    assert result["itinerary"] == revised


@pytest.mark.parametrize("second_day_closed", [False, True])
def test_one_closed_day_does_not_clear_a_two_day_choice(second_day_closed):
    req = requirements(
        days=2,
        visit_constraints=[
            {
                "constraint_id": "visit-p0",
                "place_id": "p0",
                "windows": [
                    {"day": day, "start_time": "10:00", "end_time": "14:00"} for day in (1, 2)
                ],
            }
        ],
    )
    draft = itinerary(days=2)
    draft["stops"][0].update(place_id="p2", replaces_place_id="p0")
    first = fact(value="当天闭馆", closed=True, windows=[])
    second = {**first, "day": 2, "closed": second_day_closed}
    data = {"constrained_places": {"visit-p0": {"id": "p0"}}, "planning_facts": [first, second]}
    assert confirmed_closed_replacements(req, data, Itinerary.model_validate(draft)) == (
        {("p0", 1): "p2"} if second_day_closed else {}
    )


@pytest.mark.parametrize("reroute", [True, False])
async def test_unavailable_route_requires_rerouting_even_with_locked_cap(monkeypatch, reroute):
    monkeypatch.delenv("TRIPWEAVE_EVIDENCE_FIRST")
    draft = itinerary()
    draft["stops"][0]["place_id"] = "p1"
    route_calls = []
    phases = []

    def provider(request):
        if request.url.host != "api.deepseek.com":
            if "/direction/" in request.url.path and "draft_proposal" in phases:
                route_calls.append(request.url.path)
                return httpx2.Response(200, json={"status": "1", "route": {"paths": []}})
            return map_response(request)
        body = json.loads(request.content)
        tool = body["tools"][0]["function"]["name"]
        prompt = json.loads(body["messages"][-1]["content"])
        phases.append(tool)
        if tool == "plan_skeleton":
            return reply(tool, skeleton())
        if tool == "review_report":
            assert reroute
            (row,) = prompt["route_table"]
            assert row["status"] == "map_estimate"
            return reply(tool, {"summary": "合成校验通过", "suggestions": []})
        if prompt["task"] != "first_draft":
            assert prompt["revision_days"] == [1]
            issue = next(i for i in prompt["validation_issues"] if i["code"] == "route_unavailable")
            assert (issue["day"], issue["origin_id"], issue["destination_id"]) == (1, "o", "p1")
            if reroute:
                return reply(tool, phase_packet(prompt, itinerary(), queries=[]))
        return reply(tool, phase_packet(prompt, draft, queries=[]))

    result = await run_plan(
        requirements(
            transport="walking",
            max_transport_minutes=30,
            strict_preferences=["max_transport_minutes"],
        ),
        "deepseek",
        configured(),
        transport=httpx2.MockTransport(provider),
    )
    assert len(route_calls) == 1
    if reroute:
        assert result["outcome"] == "ready", (result["error"], result["issues"])
        assert phases == ["plan_skeleton", "draft_proposal", "draft_proposal", "review_report"]
    else:
        assert result["outcome"] == "incomplete", (result["error"], result["issues"])
        assert result["daily_metrics"][0]["transport_minutes"] is None
        assert result["constraint_exceptions"] == []


async def test_optional_place_lookup_does_not_repeat_http_after_no_exact_match(monkeypatch):
    monkeypatch.delenv("TRIPWEAVE_EVIDENCE_FIRST")
    draft = itinerary()
    query = {"kind": "place_search", "query": "待核对展馆", "reason": "核对用户提出的备选"}
    lookups = 0
    revisions = 0

    def provider(request):
        nonlocal lookups, revisions
        if request.url.host != "api.deepseek.com":
            if request.url.params.get("keywords") == query["query"]:
                lookups += 1
                return httpx2.Response(200, json={"status": "1", "pois": []})
            return map_response(request)
        body = json.loads(request.content)
        tool = body["tools"][0]["function"]["name"]
        prompt = json.loads(body["messages"][-1]["content"])
        if tool == "plan_skeleton":
            return reply(tool, skeleton())
        if tool == "review_report":
            return reply(tool, {"summary": "合成校验通过", "suggestions": []})
        if prompt["task"] == "revision":
            revisions += 1
            if revisions == 1:
                assert prompt["draft"] == draft
                assert prompt["evidence_results"] == []
                assert [row["duration_minutes"] for row in prompt["route_table"]] == [5]
            else:
                assert revisions == 2
                assert prompt["evidence_results"][0]["code"] == "place_unresolved"
        return reply(tool, phase_packet(prompt, draft, queries=[query]))

    result = await run_plan(
        requirements(),
        "deepseek",
        configured(),
        previous_plan={
            "itinerary": draft,
            "places": [],
            "revision_request": "如顺路可考虑待核对展馆",
        },
        transport=httpx2.MockTransport(provider),
    )
    assert result["outcome"] == "ready", (result["error"], result["issues"])
    assert lookups == 1 and revisions == 2
    assert result["pending_place_checks"] == ["待核对展馆"]
    assert result["itinerary"] == draft


async def test_restaurant_search_center_can_differ_from_meal_and_revise_only_target_day(
    monkeypatch,
):
    monkeypatch.delenv("TRIPWEAVE_EVIDENCE_FIRST")
    plan = itinerary(days=2)
    plan["stops"].append(
        {
            "day": 2,
            "place_id": "p2",
            "kind": "meal",
            "start_time": "12:00",
            "end_time": "13:00",
            "reason": "原午餐安排",
        }
    )
    query = {
        "kind": "nearby_restaurants",
        "place_id": "p1",
        "reason": "找附近正餐",
        "meal_period": "lunch",
    }
    revisions, lookups = [], []

    def provider(request):
        if request.url.host != "api.deepseek.com":
            if request.url.path.endswith("/place/around"):
                lookups.append(request)
            return map_response(request)
        body = json.loads(request.content)
        tool = body["tools"][0]["function"]["name"]
        prompt = json.loads(body["messages"][-1]["content"])
        if tool == "plan_skeleton":
            return reply(tool, {**skeleton_for(plan), "query_requests": [{**query, "meal_day": 1}]})
        if tool == "draft_proposal" and prompt["task"] == "first_draft":
            return reply(
                tool,
                packet(plan, queries=[{**query, "meal_day": 2, "purpose": "required_for_plan"}]),
            )
        if tool == "draft_proposal":
            revisions.append(prompt["revision_days"])
            result = next(
                entry
                for entry in prompt["evidence_results"]
                if entry["query"]["kind"] == "nearby_restaurants"
            )
            assert result["query"]["meal_day"] == 2 and result["query"]["meal_period"] == "lunch"
            assert result["cache_hit"] is True, result
            return reply(tool, phase_packet(prompt, plan, queries=[]))
        assert tool == "review_report"
        assert any(item.get("meal_day") == 2 for item in prompt["meal_query_results"])
        return reply(tool, {"summary": "合成校验通过", "suggestions": []})

    result = await run_plan(
        requirements(days=2), "deepseek", configured(), transport=httpx2.MockTransport(provider)
    )
    assert result["outcome"] == "ready", result
    assert revisions == [[2]]
    assert len(lookups) == 1


async def test_luggage_collection_and_station_are_checked_as_route_stops(monkeypatch):
    monkeypatch.delenv("TRIPWEAVE_EVIDENCE_FIRST")
    plan = itinerary()
    dropoff = {
        "day": 1,
        "place_id": "p1",
        "kind": "luggage_dropoff",
        "start_time": "09:30",
        "end_time": "09:40",
        "reason": "寄存",
    }
    pickup = {
        **dropoff,
        "kind": "luggage_pickup",
        "start_time": "11:30",
        "end_time": "11:40",
        "reason": "取行李",
    }
    departure = {
        **dropoff,
        "place_id": "o",
        "kind": "departure",
        "start_time": "12:00",
        "end_time": "12:30",
        "reason": "到离城车站",
    }
    plan["stops"] = [dropoff, *plan["stops"], pickup, departure]

    def provider(request):
        if request.url.host != "api.deepseek.com":
            return map_response(request)
        tool = json.loads(request.content)["tools"][0]["function"]["name"]
        if tool == "plan_skeleton":
            return reply(tool, skeleton_for(plan))
        if tool == "draft_proposal":
            return reply(tool, packet(plan, queries=[]))
        assert tool == "review_report"
        return reply(tool, {"summary": "合成校验通过", "suggestions": []})

    result = await run_plan(
        requirements(), "deepseek", configured(), transport=httpx2.MockTransport(provider)
    )
    assert result["outcome"] == "ready", (result["error"], result["issues"], result["query_log"])
    assert [(leg["origin_id"], leg["destination_id"]) for leg in result["route_table"]] == [
        ("o", "p1"),
        ("p1", "p0"),
        ("p0", "p1"),
        ("p1", "o"),
    ]
    assert result["daily_metrics"][0]["transport_minutes"] == 20
    assert result["daily_metrics"][0]["attraction_count"] == 1


@pytest.mark.parametrize(
    ("opening_status", "defer_stage", "required"),
    [
        (None, None, False),
        ("found", None, False),
        ("unknown", None, False),
        (None, "skeleton", False),
        (None, "skeleton", True),
        ("unknown", "first_draft", False),
        ("found", "first_draft", False),
    ],
)
async def test_timed_draft_receives_routes_and_requested_facts_upfront(
    monkeypatch, opening_status, defer_stage, required
):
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
            needs = gap()["needs"] if opening_status or defer_stage else []
            if defer_stage == "skeleton":
                needs[0]["defer_opening_to_user"] = True
            return reply(tool, skeleton(needs=needs))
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
            proposal = packet(itinerary(), queries=[])
            if defer_stage == "first_draft":
                need = {**gap()["needs"][0], "defer_opening_to_user": True}
                proposal["information_needs"] = [need]
            return reply(tool, proposal)
        assert tool == "review_report"
        return reply(tool, {"summary": "合成校验通过", "suggestions": []})

    result = await run_plan(
        requirements(must_visit=["接口景点0"] if required else []),
        "deepseek",
        configured(),
        transport=httpx2.MockTransport(provider),
        on_draft=persist,
    )
    assert result["outcome"] == "ready", result
    assert result["opening_checks"] == (
        [{"place_id": "p0", "day": 1, "date": "2026-11-21", "status": "awaiting_user_confirmation"}]
        if opening_status == "unknown" or (defer_stage and opening_status is None)
        else []
    )
    assert result["planning_protocol"] == "evidence_first"
    assert events == [
        "plan_skeleton",
        "route",
        *(["research_search_plan", "search", "research_report"] if opening_status else []),
        "draft_proposal",
        "review_report",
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
