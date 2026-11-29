"""Offline regressions for scoped note repairs through the review graph."""

import json
from copy import deepcopy

import httpx2
import pytest
from draft_helpers import phase_packet, reply, route_queries
from test_planning_review import decision, report, suggestion
from test_planning_workflow import itinerary, map_response, requirements, tool_names
from test_real_planner import configured

from tripweave.real_planner import run_plan

NOTE_ID = "route-note"
UNVERIFIED_EXCERPT = "坐地铁约10分钟"
CORRECTED_REASON = "到站后参观建筑，按高德步行估算约28分钟。"
AMBIGUOUS_REASON = "步行10分钟到地铁站，随后在附近参观建筑。"


def sample_draft():
    draft = itinerary(days=2)
    draft["stops"][0].update(
        reason=f"从上一站{UNVERIFIED_EXCERPT}，到站后参观建筑。",
        transfer={
            "departure_time": "09:25",
            "arrival_time": "10:00",
            "buffer_minutes": 7,
            "rest_before": [],
            "rest_after": [],
        },
    )
    draft["stops"][1]["reason"] = AMBIGUOUS_REASON
    return draft


def route_note(**overrides):
    fields = {
        "concern": "站点备注写了未经核实的地铁耗时。",
        "requirement_basis": "本段路线仅查到步行约28分钟，已预留35分钟。",
        "proposed_change": "仅修正该站说明，沿用出发、到达与游览时刻。",
        "note_issue": {"excerpt": UNVERIFIED_EXCERPT},
    }
    return suggestion(NOTE_ID, **(fields | overrides))


async def run_review(draft, initial, response):
    model_calls, route_calls = [], []
    review_count = 0

    def provider(request):
        nonlocal review_count
        if request.url.path.endswith("/direction/walking"):
            route_calls.append(request.url.path)
            return httpx2.Response(
                200,
                json={
                    "status": "1",
                    "route": {"paths": [{"duration": "1680", "distance": "1500"}]},
                },
            )
        if request.url.host != "api.deepseek.com":
            return map_response(request)
        body = json.loads(request.content)
        (name,) = tool_names(body)
        model_calls.append((name, body))
        if name == "draft_proposal":
            context = json.loads(body["messages"][-1]["content"])
            answer = phase_packet(context, draft, queries=route_queries(draft, transport="walking"))
        elif name == "review_report":
            review_count += 1
            answer = initial if review_count == 1 or response is None else report()
        else:
            assert name == "respond_to_review" and response is not None
            answer = response
        return reply(name, answer, len(model_calls))

    result = await run_plan(
        requirements(days=2, transport="walking"),
        "deepseek",
        configured(),
        transport=httpx2.MockTransport(provider),
    )
    return result, model_calls, route_calls


async def test_note_only_repair_preserves_schedule_and_uses_existing_route_evidence():
    original = sample_draft()
    edit = {"suggestion_id": NOTE_ID, "reason": CORRECTED_REASON}
    result, calls, routes = await run_review(
        original,
        report(route_note()),
        {"decisions": [decision(NOTE_ID, action="revise")], "note_edits": [edit]},
    )

    expected = deepcopy(original)
    expected["stops"][0]["reason"] = CORRECTED_REASON
    assert result["outcome"] == "ready", result
    assert result["itinerary"] == expected
    assert result["review"]["original_draft"] == original
    assert result["review"]["planner_response"]["note_edits"] == [edit]
    assert result["review"]["planner_response"]["revised_itinerary"] == expected
    assert len(routes) == 2

    review_contexts = [
        json.loads(body["messages"][-1]["content"])
        for name, body in calls
        if name == "review_report"
    ]
    initial, final = review_contexts
    assert initial["draft"] == original and final["draft"] == expected
    assert initial["route_table"][0]["stop_reason"] == original["stops"][0]["reason"]
    assert final["route_table"][0]["stop_reason"] == CORRECTED_REASON
    assert [
        {k: v for k, v in row.items() if k != "stop_reason"} for row in initial["route_table"]
    ] == result["route_table"]
    assert [
        {k: v for k, v in row.items() if k != "stop_reason"} for row in final["route_table"]
    ] == result["route_table"]
    assert initial["route_table"][0]["duration_minutes"] == 28
    assert initial["route_table"][0]["buffer_minutes"] == 7


@pytest.mark.parametrize("patch_day", [1, 2], ids=["overwrites-note-stop", "separate-day"])
async def test_mixed_review_edits_cannot_overwrite_the_cited_stop(patch_day):
    draft = sample_draft()
    day_stop = draft["stops"][patch_day - 1]
    structural = suggestion(
        "visit-duration",
        positions=[{"day": patch_day, "stop_number": 1, "place_id": day_stop["place_id"]}],
    )
    extended = {**day_stop, "end_time": "11:15"}
    result, _, _ = await run_review(
        draft,
        report(route_note(), structural),
        {
            "decisions": [
                decision(NOTE_ID, action="revise"),
                decision("visit-duration", action="revise"),
            ],
            "note_edits": [{"suggestion_id": NOTE_ID, "reason": CORRECTED_REASON}],
            "patch": {"days": [{"day": patch_day, "stops": [extended]}]},
        },
    )

    if patch_day == 1:
        assert result["outcome"] == "incomplete", result
        assert result["draft"] == draft
        assert "无法合并独立说明修改" in result["error"]
    else:
        assert result["outcome"] == "ready", result
        assert result["itinerary"]["stops"] == [
            {**draft["stops"][0], "reason": CORRECTED_REASON},
            extended,
        ]


@pytest.mark.parametrize(
    "overrides",
    [
        {"note_issue": {"excerpt": AMBIGUOUS_REASON}},
        {
            "positions": [
                {"day": 1, "stop_number": 1, "place_id": "p0"},
                {"day": 2, "stop_number": 1, "place_id": "p1"},
            ],
        },
    ],
    ids=["quote-from-different-stop", "two-stops"],
)
async def test_note_opinion_must_quote_one_current_stop(overrides):
    draft = sample_draft()
    result, calls, _ = await run_review(draft, report(route_note(**overrides)), None)

    assert result["outcome"] == "incomplete", result
    assert result["draft"] == draft
    assert result["review"]["status"] != "disputed"
    assert any(name == "review_report" for name, _ in calls)
    assert all(name != "respond_to_review" for name, _ in calls)


@pytest.mark.parametrize(
    "variant",
    [
        "day-patch",
        "query",
        "unknown-id",
        "declined",
        "duplicate",
        "empty",
        "unchanged",
        "missing",
    ],
)
async def test_invalid_note_edits_leave_original_draft_intact(variant):
    draft = sample_draft()
    edit = {"suggestion_id": NOTE_ID, "reason": CORRECTED_REASON}
    response = {"decisions": [decision(NOTE_ID, action="revise")], "note_edits": [edit]}
    if variant == "day-patch":
        altered_stop = {**draft["stops"][0], "start_time": "10:30"}
        response = {
            "decisions": response["decisions"],
            "patch": {"days": [{"day": 1, "stops": [altered_stop]}]},
        }
    elif variant == "query":
        response["query_requests"] = [
            {
                "kind": "route",
                "origin_id": "o",
                "destination_id": "p0",
                "transport": "walking",
                "reason": "已经有路线证据，需要复用。",
            }
        ]
    elif variant == "unknown-id":
        edit["suggestion_id"] = "unknown"
    elif variant == "declined":
        response["decisions"] = [decision(NOTE_ID)]
    elif variant == "duplicate":
        response["note_edits"].append(dict(edit))
    elif variant == "empty":
        edit["reason"] = ""
    elif variant == "unchanged":
        edit["reason"] = draft["stops"][0]["reason"]
    elif variant == "missing":
        del response["note_edits"]

    result, calls, _ = await run_review(draft, report(route_note()), response)

    assert result["outcome"] == "incomplete", result
    assert result["draft"] == draft
    assert result["review"]["status"] != "disputed"
    assert sum(name == "review_report" for name, _ in calls) == 1
