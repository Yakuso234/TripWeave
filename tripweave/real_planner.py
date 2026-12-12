"""Real-map planning: deterministic scheduling or a DeepSeek tool loop. No fixture fallback."""

import asyncio
import json
import math
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import TypedDict

import httpx2
from langgraph.graph import END, START, StateGraph
from openai import AsyncOpenAI
from pydantic import ValidationError
from pydantic_ai import Agent, ToolOutput
from pydantic_ai.exceptions import (
    ModelConnectionError,
    ModelHTTPError,
    UnexpectedModelBehavior,
    UsageLimitExceeded,
)
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.profiles.openai import OpenAIModelProfile
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.usage import RunUsage, UsageLimits

from .api_cost import estimate_cost
from .attraction_picker import attraction_keywords
from .domain import Itinerary, Requirements, Stop, clock, minutes
from .draft_contracts import (
    DECISION_ISSUE_CODES,
    DraftPatchError,
    DraftProposal,
    PacingExceptionProposal,
    RequiredVisitExceptionProposal,
    ScopedRevision,
    SkeletonProposal,
    UserDecisionRequest,
    UserEditRevision,
    apply_itinerary_patch,
    check_draft_identity,
    eligible_pacing_issue,
    hotel_revision_days,
    issue_reference,
    linked_revision_days,
    pacing_exceptions,
    packet_context,
)
from .evidence import load_evidence
from .maps import MapClient, MapError, PlaceUnresolved, cached_route, distance
from .model_usage import ModelUsageRecorder
from .pacing import daily_metrics, pacing_issues
from .planning_assist import (
    PLANNER_ASSIST_INSTRUCTIONS,
    SKELETON_ASSIST_INSTRUCTIONS,
    AssistSession,
    advice_applied,
    fingerprint,
)
from .planning_check import SemanticCheckSession
from .planning_continuation import PlanningContinuation, fact_key
from .planning_contracts import (
    PlanningInformationRequest,
    TimeWindow,
    preflight_requirements,
    validate_research_facts,
    validate_visit_constraints,
)
from .planning_prompts import (
    REVISION_ROUTE_COMPARISON,
    SKELETON_INSTRUCTIONS,
    TIMED_DRAFT_EVIDENCE,
    USER_EDIT_INSTRUCTIONS,
    planner_instructions,
)
from .planning_research import research_limit, research_missing_information
from .planning_review import (
    ReviewContractError,
    ReviewReport,
    ReviewSession,
    apply_review_note_edits,
    validate_positions,
    validate_response,
)
from .planning_revision import REVISION_DISPATCH_INSTRUCTIONS, RevisionBatch
from .query_executor import MAX_BATCH_QUERIES, QueryExecutor, query_key
from .research_evidence import FIELD_NAMES, diagnostic, usable_research_fact
from .route_evidence import (
    hotel_comparisons,
    hotel_shortlist,
    planned_legs,
    reconcile_estimated_arrivals,
    route_table,
)
from .route_tradeoff import path_minutes, shortlist_tradeoff
from .settings import Settings


def map_configured(settings: Settings) -> bool:
    return bool(settings.amap_api_key and settings.amap_api_key.get_secret_value().strip())


def same_city(origin: dict, place: dict) -> bool:
    """Compare provider city codes, or exact city names when a code is omitted.

    Basic POI searches can omit citycode while still returning cityname. Never
    infer locality from proximity or from a user-supplied place name.
    """
    origin_code = (origin.get("citycode") or "").strip()
    place_code = (place.get("citycode") or "").strip()
    if origin_code and place_code:
        return origin_code == place_code
    origin_city = (origin.get("city") or "").strip()
    place_city = (place.get("city") or "").strip()
    return bool(origin_city and place_city and origin_city == place_city)


async def discover_attractions(req: Requirements, maps: MapClient) -> list[dict]:
    keywords = list(dict.fromkeys([*attraction_keywords(req, limit=2), "景点", "风景名胜"]))[:2]
    attractions = {}
    for query in keywords:
        for place in await maps.search(query, req.city, "110000|140000", 8):
            attractions.setdefault(place["id"], place)
    if not attractions and "景点" not in keywords:
        for place in await maps.search("景点", req.city, "110000|140000", 8):
            attractions.setdefault(place["id"], place)
    return list(attractions.values())


async def trip_weather(req: Requirements, origin: dict, maps: MapClient) -> dict:
    dates = [(req.date + timedelta(days=day)).isoformat() for day in range(req.days)]
    unknown = {"days": [], "missing_dates": dates}
    today = (datetime.now(UTC) + timedelta(hours=8)).date()
    if req.date > today + timedelta(days=3) or dates[-1] < today.isoformat():
        return {**unknown, "status": "outside_forecast_window"}
    adcode = origin.get("adcode") or ""
    try:
        async with asyncio.timeout(4):
            if not (len(adcode) == 6 and adcode.isascii() and adcode.isdecimal()):
                adcode = await maps.administrative_code(origin)
            if not (len(adcode) == 6 and adcode.isascii() and adcode.isdecimal()):
                return {**unknown, "status": "unavailable"}
            forecast = await maps.weather_forecast(adcode)
    except MapError, TimeoutError:
        return {**unknown, "status": "unavailable"}
    rows = forecast["days"] if forecast else {}
    days = [
        {"day": day, "date": date, **rows[date]}
        for day, date in enumerate(dates, 1)
        if date >= today.isoformat() and date in rows
    ]
    return {
        "status": "available" if days else "unavailable",
        "source": "高德天气预报",
        "area": origin.get("area") or origin.get("city") or req.city,
        "adcode": adcode,
        "issued_at": forecast["issued_at"] if forecast else None,
        "days": days,
        "missing_dates": [date for date in dates if date < today.isoformat() or date not in rows],
    }


async def prepare(
    req: Requirements, maps: MapClient, trace: list, hotels_only: bool = False
) -> dict:
    origin = await maps.resolve(req.origin_query, req.city, label="出发点")
    booking = (
        await maps.resolve(req.booking_query, req.city, label="预约地点")
        if req.booking_query
        else None
    )
    hotel_keyword = {"balanced": "酒店", "value": "经济型酒店", "riverside": "江景酒店"}[
        req.hotel_preference
    ]
    hotels = await maps.search(hotel_keyword, req.city, "100000", 12) if req.hotel_nights else []
    center = booking or origin
    hotels.sort(key=lambda h: distance(h, center))
    if req.hotel_id and req.hotel_nights:
        if req.hotel_id not in {h["id"] for h in hotels}:
            path = "/v3/place/detail"
            data = await maps.request(path, {"id": req.hotel_id, "extensions": "base"})
            extra = next(
                (p for p in maps.read_places(data, path=path) if p["id"] == req.hotel_id), None
            )
            if not extra or not str(extra["type"]).startswith("住宿"):
                raise MapError("之前选择的住宿已无法确认，请重新查询并选择")
            # A detail lookup ignores the current city filter: a previously selected
            # hotel must not silently survive a destination change.
            if not (origin.get("citycode") and extra.get("citycode")) and not (
                origin.get("city") and extra.get("city")
            ):
                raise MapError("无法确认手选酒店是否位于当前城市，请重新查询住宿候选")
            if not same_city(origin, extra):
                raise MapError("手选酒店不在当前目的地城市，请重新查询并选择住宿")
            hotels.insert(0, extra)
        hotel = next(h for h in hotels if h["id"] == req.hotel_id)
    else:
        hotel = hotels[0] if hotels else None
    if req.hotel_nights and not hotel:
        raise MapError("未找到住宿地点，请更换出发片区或检查地图查询权限")
    rooms, nights = math.ceil(req.party_size / 2), req.hotel_nights
    for h in hotels:
        h.update(
            {
                "nightly_rate": None,
                "estimated_total": None,
                "nights": nights,
                "rooms": rooms,
                "reserved_budget": req.hotel_budget * nights * rooms,
                "availability": "未知",
                "room": "房型、可住人数与早餐待确认",
                "benefits": ["靠近出发或固定预约片区", "来自真实高德酒店POI查询"],
                "tradeoff": "地图未提供可靠的实时房价或空房，需在订房平台核实。",
                "eligible": None,
                "selection_reason": "按出发地点/预约位置的地理接近程度推荐；不把预算上限当作房价。",
            }
        )
    if hotels_only:
        return {
            "origin": origin,
            "booking": booking,
            "hotels": hotels,
            "hotel": hotel,
            "attractions": [],
        }
    attractions = await discover_attractions(req, maps)
    unique = {
        p["id"]: p
        for p in attractions
        if p["id"] not in {origin["id"], booking["id"] if booking else None}
    }
    required = {}
    for query in dict.fromkeys(name.strip() for name in req.must_visit if name.strip()):
        place = await maps.resolve(query, req.city, label="必去景点")
        required[place["id"]] = place
    for selected in req.selected_attractions:
        place = next((p for p in attractions if p["id"] == selected.id), None)
        if place is None:
            path = "/v3/place/detail"
            data = await maps.request(path, {"id": selected.id, "extensions": "base"})
            place = next(
                (p for p in maps.read_places(data, path=path) if p["id"] == selected.id), None
            )
        if not place or place["name"] != selected.name or not same_city(origin, place):
            raise MapError(f"无法确认已选景点「{selected.name}」，请返回选景页重新选择。")
        required[place["id"]] = place
    constrained_places = {}
    for constraint in req.visit_constraints:
        if constraint.place_id:
            place = maps.places.get(constraint.place_id)
            if place is None:
                path = "/v3/place/detail"
                body = await maps.request(path, {"id": constraint.place_id, "extensions": "base"})
                place = next(
                    (
                        p
                        for p in maps.read_places(body, path=path)
                        if p["id"] == constraint.place_id
                    ),
                    None,
                )
            if not place or not same_city(origin, place):
                raise MapError("无法确认景点时间要求中的地点，请核对地点和城市")
            if constraint.place_query and place["name"] != constraint.place_query.strip():
                raise MapError("景点时间要求的地点名称与ID不一致，请重新填写")
        else:
            place = await maps.resolve(constraint.place_query, req.city, label="景点时间要求的地点")
        constrained_places[constraint.constraint_id] = place
        required[place["id"]] = place
    unique.update(required)
    if not unique:
        raise MapError("没有查到可规划的景点，请更换兴趣或目的地")
    trace.append(
        {
            "event": "map",
            "detail": f"查询到{len(unique)}个景点、{len(hotels)}个酒店候选；地点为真实接口结果，房价未知",
        }
    )
    return {
        "origin": origin,
        "booking": booking,
        "hotels": hotels,
        "hotel": hotel,
        "attractions": list(unique.values()),
        "must_visit": list(required.values()),
        "constrained_places": constrained_places,
    }


def costs(req: Requirements, itinerary: Itinerary) -> dict:
    accommodation = req.hotel_budget * req.hotel_nights * math.ceil(req.party_size / 2)
    food = sum(s.kind == "meal" for s in itinerary.stops) * req.party_size * 65
    return {
        "accommodation": accommodation,
        "food": food,
        "tickets": None,
        "transport": None,
        "total": None,
        "subtotal": accommodation + food,
        "budget": req.budget_total,
        "remaining": req.budget_total - accommodation - food,
        "scope": "全体人数估算；住宿按每间每晚期望金额、餐饮按65元/人/餐预留；不是实际报价或最高费用承诺，门票/交通/购物/往返大交通待补充",
        "estimated": True,
        "currency": "CNY",
    }


def buffer_advisories(req, output, data, maps, *, routes=None):
    """Cached evidence only. Low spare time never blocks or starts model repair."""
    if routes is None:
        routes = route_table(req, output, data["origin"]["id"], maps.cache)
    warnings = []
    for row in routes:
        margin = row["buffer_minutes"]
        if margin is None or not 0 <= margin < 5:
            continue
        upper_bound = row["buffer_basis"] == "upper_bound"
        detail = (
            f"站间最多余{margin}分钟，实际出发或休息时间待核对。"
            if upper_bound
            else f"扣除地图路程和已安排的休息后，缓冲约{margin}分钟，可酌情多留一点；此项仅提醒。"
        )
        day, number = row["day"], row["stop_number"]
        warnings.append(
            {
                "category": "advisory",
                "severity": "warning",
                "code": "low_travel_buffer",
                "day": day,
                "stop_number": number,
                "place_id": row["destination_id"],
                "maximum_minutes" if upper_bound else "actual_minutes": margin,
                "suggested_minutes": 5,
                "message": f"第{day}天第{number}站：{detail}",
            }
        )
    return warnings


def ticket_status(itinerary: Itinerary | None):
    if itinerary and any(stop.kind in {"activity", "booking"} for stop in itinerary.stops):
        # Reservation facts do not say whether a ticket purchase is required
        # or whether admission inventory is available.
        return {"purchase_requirement": "unverified", "availability": "unverified"}
    return None


def ticket_checks(req, draft, data, requests, facts):
    if not draft:
        return []
    required = {
        (data["constrained_places"][constraint.constraint_id]["id"], window.day)
        for constraint in req.visit_constraints
        if constraint.require_ticket_confirmation
        and constraint.constraint_id in data.get("constrained_places", {})
        for window in constraint.windows
    }
    requested = {
        need["place_id"]
        for request in requests
        for need in request["needs"]
        if "ticket_availability" in need["fields"]
    }
    confirmed = {
        (f["place_id"], f["day"], f.get("start_time"))
        for f in facts
        if f["field"] == "ticket_availability" and f.get("evidence_status") == "user_reported"
    }
    requested.update(key[0] for key in confirmed)
    checks = []
    for stop in draft.stops:
        scope = (stop.place_id, stop.day)
        if stop.kind not in {"activity", "booking"} or (
            scope not in required and stop.place_id not in requested
        ):
            continue
        sources = {
            s["url"]: s
            for f in facts
            if f["place_id"] == stop.place_id and f["day"] == stop.day and usable_research_fact(f)
            for s in f.get("sources", [])
            if s.get("url")
        }
        checks.append(
            {
                "place_id": stop.place_id,
                "day": stop.day,
                "start_time": stop.start_time,
                "required": scope in required,
                "confirmed": (*scope, stop.start_time) in confirmed,
                "sources": list(sources.values())[:3],
            }
        )
    return checks


def preference_deviations(req, output, data, maps, metrics=None):
    """Read cached evidence only; never move a stop or fetch more data."""
    if metrics is None:
        travel = {}
        for day in range(1, req.days + 1):
            previous = output.hotel_id if 2 <= day <= req.hotel_nights + 1 else data["origin"]["id"]
            duration, complete = 0, True
            for stop in (s for s in output.stops if s.day == day):
                leg = cached_route(maps.cache, previous, stop.place_id, req.transport)
                if previous != stop.place_id:
                    if leg is None:
                        complete = False
                    else:
                        duration += leg["duration_minutes"]
                previous = stop.place_id
            travel[day] = duration if complete else None
        metrics = daily_metrics(req, output, data.get("experience_groups", []), travel)
    deviations = [i for i in pacing_issues(metrics) if i["category"] == "preference_deviation"]

    def add(code, message, **details):
        deviations.append(
            {
                "category": "preference_deviation",
                "severity": "warning",
                "code": code,
                "message": message,
                **details,
            }
        )

    for day in range(1, req.days + 1):
        stops = [s for s in output.stops if s.day == day]
        if not stops:
            continue
        origin = output.hotel_id if 2 <= day <= req.hotel_nights + 1 else data["origin"]["id"]
        leg = cached_route(maps.cache, origin, stops[0].place_id, req.transport)
        duration = 0 if origin == stops[0].place_id else leg["duration_minutes"] if leg else None
        if "start_time" not in req.strict_preferences and (
            duration is not None or stops[0].transfer
        ):
            explicit = stops[0].transfer
            departure = (
                minutes(explicit.departure_time)
                if explicit
                else minutes(stops[0].start_time) - duration
            )
            if (
                departure != minutes(req.start_time)
                if explicit
                else 0 <= departure < minutes(req.start_time)
            ):
                add(
                    "preferred_start_time",
                    f"第{day}天{'实际拟定' if explicit else '最迟需'}{clock(departure)}出发，与期望{req.start_time}不同。",
                    day=day,
                    actual=clock(departure),
                    target=req.start_time,
                )
        latest = max(s.end_time for s in stops)
        if "end_time" not in req.strict_preferences and latest > req.end_time:
            add(
                "preferred_end_time",
                f"第{day}天结束于{latest}，晚于期望{req.end_time}。",
                day=day,
                actual=latest,
                target=req.end_time,
            )
    reserved = costs(req, output)
    if reserved["remaining"] < 0:
        add(
            "expected_budget",
            f"住宿与餐饮估算预留{reserved['subtotal']}元，超过期望金额{req.budget_total}元；实际价格仍未核实。",
            actual=reserved["subtotal"],
            target=req.budget_total,
            basis="estimated_reserve",
        )
    return deviations


def leg_timing_issues(
    day: int,
    stop_number: int,
    stop: Stop,
    previous: dict,
    target: dict,
    end: int,
    travel_minutes: int,
) -> list[dict]:
    issues = []

    def fail(code, message, **details):
        issues.append({"category": "draft_error", "code": code, "message": message, **details})

    timing = stop.transfer
    departure = minutes(timing.departure_time) if timing else end
    if departure < end:
        fail(
            "departure_before_previous_end",
            f"第{day}天第{stop_number}站：实际出发{clock(departure)}早于上一站结束{clock(end)}",
            day=day,
            stop_number=stop_number,
            place_id=stop.place_id,
            departure_time=clock(departure),
            previous_end=clock(end),
        )
    minimum_arrival = departure + travel_minutes
    if timing and minutes(timing.arrival_time) < minimum_arrival:
        fail(
            "transfer_duration",
            f"第{day}天第{stop_number}站：{timing.departure_time}出发、{timing.arrival_time}到达，所留时间不足地图所需{travel_minutes}分钟",
            day=day,
            stop_number=stop_number,
            place_id=stop.place_id,
            field="transfer.arrival_time",
            origin_id=previous["id"],
            destination_id=target["id"],
            departure_time=timing.departure_time,
            scheduled_arrival=timing.arrival_time,
            available_minutes=minutes(timing.arrival_time) - departure,
            travel_minutes=travel_minutes,
            shortfall_minutes=minimum_arrival - minutes(timing.arrival_time),
        )
    arrival = max(minimum_arrival, minutes(timing.arrival_time)) if timing else minimum_arrival
    rest_end = arrival
    if timing:
        for field, rests, lower, upper in (
            ("rest_before", timing.rest_before, end if stop_number > 1 else 0, departure),
            ("rest_after", timing.rest_after, arrival, minutes(stop.start_time)),
        ):
            previous_rest_end = lower
            for rest_number, rest in sorted(
                enumerate(rests, 1), key=lambda item: item[1].start_time
            ):
                start_rest, end_rest = minutes(rest.start_time), minutes(rest.end_time)
                if start_rest < previous_rest_end or end_rest > upper:
                    fail(
                        "rest_timing",
                        f"第{day}天第{stop_number}站：{field}第{rest_number}段休息{rest.start_time}–{rest.end_time}与上一站、交通或下一站冲突",
                        day=day,
                        stop_number=stop_number,
                        place_id=stop.place_id,
                        field=f"transfer.{field}[{rest_number - 1}]",
                        expected_start_not_before=lower,
                        expected_end_not_after=upper,
                        actual_start=rest.start_time,
                        actual_end=rest.end_time,
                    )
                previous_rest_end = max(previous_rest_end, end_rest)
            if field == "rest_after" and rests:
                rest_end = max(rest_end, max(minutes(r.end_time) for r in rests))
    earliest = rest_end
    if minutes(stop.start_time) < earliest:
        day_offset, minute_of_day = divmod(earliest, 24 * 60)
        arrival_time = clock(minute_of_day)
        arrival_label = f"第{day + day_offset}天 {arrival_time}" if day_offset else arrival_time
        fail(
            "connection",
            f"第{day}天第{stop_number}站：从{previous['name']} {clock(departure)}出发，"
            f"到{target['name']}需{travel_minutes}分钟，"
            f"原定{stop.start_time}开始，扣除已安排休息后最早{arrival_label}开始本站",
            day=day,
            stop_number=stop_number,
            origin_id=previous["id"],
            destination_id=target["id"],
            departure_time=clock(departure),
            travel_minutes=travel_minutes,
            buffer_minutes=timing.buffer_minutes if timing else 0,
            rest_after=[r.model_dump() for r in timing.rest_after] if timing else [],
            scheduled_start=stop.start_time,
            available_minutes=minutes(stop.start_time) - departure,
            required_minutes=earliest - departure,
            shortfall_minutes=earliest - minutes(stop.start_time),
            earliest_arrival_day=day + arrival // (24 * 60),
            earliest_arrival_time=clock(arrival % (24 * 60)),
            earliest_start_day=day + day_offset,
            earliest_start_time=arrival_time,
        )
    return issues


def unavailable_route_issue(day: int, number: int, origin: dict, target: dict) -> dict:
    return {
        "category": "draft_error",
        "code": "route_unavailable",
        "day": day,
        "stop_number": number,
        "place_id": target["id"],
        "origin_id": origin["id"],
        "destination_id": target["id"],
        "message": f"第{day}天第{number}站：{origin['name']}到{target['name']}的耗时无法核实，请改用可核实的路线或调整站点。",
    }


async def validate(req: Requirements, output: Itinerary, data: dict, maps: MapClient) -> list[dict]:
    errors = []
    known_travel_by_day: dict[int, int | None] = {}
    pending_routes = {tuple(pair) for pair in data.get("pending_route_checks", [])}

    def fail(code, message, **details):
        errors.append({"category": "draft_error", "code": code, "message": message, **details})

    hotels = {h["id"]: h for h in data["hotels"]}
    if req.hotel_nights and output.hotel_id not in hotels:
        fail("hotel", "住宿必须引用已查询的真实酒店候选")
    if not req.hotel_nights and output.hotel_id:
        fail("hotel", "未安排住宿的行程不应增加酒店")
    if req.hotel_id and req.hotel_nights and output.hotel_id != req.hotel_id:
        fail("hotel_choice", "不能擅自替换手选酒店")
    if any(s.day > req.days for s in output.stops):
        fail("day", "活动超出旅行天数")
    booking = data["booking"]

    def is_legacy_booking(stop: Stop) -> bool:
        return (
            booking is not None
            and stop.kind == "booking"
            and stop.place_id == booking["id"]
            and stop.day == req.booking_day
            and stop.start_time == req.booking_start
            and stop.end_time == req.booking_end
        )

    def is_fixed_booking(stop: Stop) -> bool:
        return is_legacy_booking(stop) or any(
            constraint.fixed
            and stop.kind == "booking"
            and stop.place_id
            == data.get("constrained_places", {}).get(constraint.constraint_id, {}).get("id")
            and stop.day == constraint.windows[0].day
            and stop.start_time == constraint.windows[0].start_time
            and stop.end_time == constraint.windows[0].end_time
            for constraint in req.visit_constraints
        )

    visits: dict[str, list[tuple[Stop, int]]] = {}
    booking_occurrences: list[tuple[Stop, int]] = []
    for day in range(1, req.days + 1):
        previous = (
            data["origin"]
            if not 2 <= day <= req.hotel_nights + 1
            else hotels.get(output.hotel_id, data["origin"])
        )
        end = minutes(req.start_time) if "start_time" in req.strict_preferences else 0
        day_stops = [s for s in output.stops if s.day == day]
        if day <= req.hotel_nights and (
            not day_stops
            or day_stops[-1].kind != "hotel"
            or day_stops[-1].place_id != output.hotel_id
        ):
            fail("hotel_return", f"第{day}天最后一站必须返回所选酒店，类型须为 hotel", day=day)
        known_travel_by_day[day] = 0
        for stop_number, stop in enumerate(day_stops, start=1):
            target = maps.places.get(stop.place_id)
            if not target:
                fail("identity", "模型使用了未经查询的地点", day=day, stop_number=stop_number)
                continue
            if stop.kind == "hotel" and stop.place_id != output.hotel_id:
                fail("hotel_identity", "返回住宿的地点必须与所选酒店一致")
            if booking and stop.place_id == booking["id"]:
                booking_occurrences.append((stop, stop_number))
            elif stop.kind == "booking" and not is_fixed_booking(stop):
                fail(
                    "booking_identity",
                    f"第{day}天第{stop_number}站（{target['name']}）不是用户确认的固定预约",
                    day=day,
                    stop_number=stop_number,
                    place_id=stop.place_id,
                )
            if (previous["id"], target["id"]) in pending_routes:
                leg = cached_route(maps.cache, previous["id"], target["id"], req.transport)
            else:
                leg = await maps.route(previous, target, req.city, req.transport)
            travel_minutes = leg["duration_minutes"] if leg else 0
            if leg is None and previous["id"] != target["id"]:
                errors.append(unavailable_route_issue(day, stop_number, previous, target))
                known_travel_by_day[day] = None
            elif known_travel_by_day[day] is not None:
                known_travel_by_day[day] += travel_minutes
            errors.extend(
                leg_timing_issues(day, stop_number, stop, previous, target, end, travel_minutes)
            )
            if minutes(stop.end_time) <= minutes(stop.start_time) or (
                "end_time" in req.strict_preferences
                and minutes(stop.end_time) > minutes(req.end_time)
            ):
                fail(
                    "time",
                    f"第{day}天第{stop_number}站（{target['name']}）安排为"
                    f"{stop.start_time}–{stop.end_time}，结束必须晚于开始且不晚于{req.end_time}",
                    day=day,
                    stop_number=stop_number,
                    place_id=target["id"],
                    scheduled_start=stop.start_time,
                    scheduled_end=stop.end_time,
                    latest_end=req.end_time,
                )
            if stop.kind in ("activity", "booking"):
                visits.setdefault(stop.place_id, []).append((stop, stop_number))
            previous, end = target, minutes(stop.end_time)
    errors.extend(
        i
        for i in pacing_issues(
            daily_metrics(req, output, data.get("experience_groups", []), known_travel_by_day)
        )
        if i["category"] == "draft_error"
    )
    group_by_id = {
        member: group["group_id"]
        for group in data.get("experience_groups", [])
        for member in group["members"]
    }
    grouped_visits = {}
    for place_id, occurrences in visits.items():
        grouped_visits.setdefault(group_by_id.get(place_id, place_id), []).extend(occurrences)
    for group_id, occurrences in grouped_visits.items():
        # A real visit may resume after lunch on the same day. Count one place,
        # retain both time segments, and still check each connection/window.
        # Different POI aliases and repeated visits on other days remain checked.
        representatives = {}
        for stop, number in occurrences:
            key = (stop.day, stop.place_id)
            if key not in representatives or is_fixed_booking(stop):
                representatives[key] = (stop, number)
        occurrences = list(representatives.values())
        # Distinct user-confirmed appointments may legitimately repeat a venue.
        fixed = [occurrence for occurrence in occurrences if is_fixed_booking(occurrence[0])]
        if fixed:
            occurrences = [fixed[0]] + [
                occurrence for occurrence in occurrences if not is_fixed_booking(occurrence[0])
            ]
        if len(occurrences) < 2:
            continue
        occurrences.sort(key=lambda item: (item[0].day, item[1]))
        place_id = occurrences[0][0].place_id
        name = " / ".join(dict.fromkeys(maps.places[s.place_id]["name"] for s, _ in occurrences))
        keep_index = next(
            (i for i, (stop, _) in enumerate(occurrences) if is_fixed_booking(stop)), None
        )
        if keep_index is None:
            locations = [
                {
                    "day": stop.day,
                    "stop_number": number,
                    "start_time": stop.start_time,
                    "place_id": stop.place_id,
                    "place_name": maps.places[stop.place_id]["name"],
                }
                for stop, number in occurrences
            ]
            positions = "、".join(
                f"第{item['day']}天第{item['stop_number']}站" for item in locations
            )
            fail(
                "duplicate",
                f"「{name}」重复安排在{positions}。根据路线和时间选择保留一站，修订其余重复安排",
                place_id=place_id,
                place_name=name,
                experience_group=group_id,
                occurrences=locations,
                related_days=sorted({stop.day for stop, _ in occurrences}),
            )
            continue
        kept, kept_number = occurrences[keep_index]
        for i, (stop, stop_number) in enumerate(occurrences):
            if i == keep_index:
                continue
            fail(
                "duplicate",
                f"「{name}」重复安排。保留第{kept.day}天第{kept_number}站，"
                f"请修订第{stop.day}天第{stop_number}站",
                place_id=stop.place_id,
                place_name=maps.places[stop.place_id]["name"],
                experience_group=group_id,
                day=stop.day,
                stop_number=stop_number,
                keep_day=kept.day,
                keep_stop_number=kept_number,
                keep_kind=kept.kind,
                keep_place_id=kept.place_id,
            )
    closed = confirmed_closed_replacements(req, data, output)
    for place in data.get("must_visit", []):
        if place["id"] not in visits and not any(place["id"] == original for original, _ in closed):
            fail("must_visit", f"未安排必去景点：{place['name']}", place_id=place["id"])
    if booking and not any(is_legacy_booking(stop) for stop, _ in booking_occurrences):
        occurrences = [
            {
                "stop_number": number,
                **stop.model_dump(include={"day", "kind", "start_time", "end_time"}),
            }
            for stop, number in booking_occurrences
        ]
        visit_days = {stop.day for stop, _ in visits.get(booking["id"], [])}
        actual = "、".join(
            f"第{stop.day}天第{number}站 {stop.start_time}–{stop.end_time}（{stop.kind}）"
            for stop, number in booking_occurrences
        )
        fail(
            "booking",
            f"第{req.booking_day}天 {req.booking_start}–{req.booking_end} 必须保留"
            f"「{booking['name']}」的固定预约（booking）。"
            + (f"草稿中该地点排在{actual}" if actual else "草稿中缺少该地点"),
            day=req.booking_day,
            place_id=booking["id"],
            place_name=booking["name"],
            expected_start=req.booking_start,
            expected_end=req.booking_end,
            expected_kind="booking",
            occurrences=occurrences,
            required_days=sorted(visit_days | {req.booking_day}),
        )
    errors.extend(
        validate_visit_constraints(
            req, output, data.get("constrained_places", {}), closed_replacements=closed
        )
    )
    errors.extend(validate_research_facts(output, data.get("planning_facts", [])))
    return errors


async def schedule_day(req, data, maps, day, stops, used):
    hotel, booking = data["hotel"], data["booking"]
    duration = {"relaxed": 90, "balanced": 60, "full": 45}[req.pace]
    previous = data["origin"] if not 2 <= day <= req.hotel_nights + 1 else hotel
    now, end_limit, count = minutes(req.start_time), minutes(req.end_time), 0
    fixed = booking if booking and req.booking_day == day else None

    async def add(target, start, end, kind, title, reason, day=day):
        nonlocal previous, now, count
        stops.append(
            Stop(
                day=day,
                place_id=target["id"],
                start_time=clock(start),
                end_time=clock(end),
                kind=kind,
                title=title,
                reason=reason,
            )
        )
        previous, now = target, end
        if kind in ("activity", "booking"):
            used.add(target["id"])
            count += 1

    async def fill(limit, maximum):
        nonlocal count
        for target in sorted(data["attractions"], key=lambda p: distance(p, previous)):
            if target["id"] in used or count >= maximum:
                continue
            leg = await maps.route(previous, target, req.city, req.transport)
            start = now + leg["duration_minutes"] + 10
            end = start + duration
            latest = limit
            if fixed and now < minutes(req.booking_start):
                next_leg = await maps.route(target, fixed, req.city, req.transport)
                latest = min(latest, minutes(req.booking_start) - next_leg["duration_minutes"] - 15)
            if end <= latest:
                await add(
                    target,
                    start,
                    end,
                    "activity",
                    target["name"],
                    f"预计停留{duration}分钟，预留10分钟找入口与缓冲；开放与门票需确认。",
                )

    cap = req.max_attractions if req.max_attractions is not None else 20
    await fill(min(12 * 60, end_limit), min(2, cap - bool(fixed)))

    async def add_lunch(before_booking: bool) -> bool:
        lunch = max(now, 12 * 60)
        latest = min(end_limit, minutes(req.booking_start)) if before_booking else end_limit
        if lunch + 50 > latest or lunch > 14 * 60 + 30:
            return False
        restaurants = await maps.nearby(previous)
        target = restaurants[0] if restaurants else previous
        leg = await maps.route(previous, target, req.city, req.transport)
        start = lunch + leg["duration_minutes"]
        if start + 50 > latest:
            return False
        if before_booking:
            next_leg = await maps.route(target, fixed, req.city, req.transport)
            if start + 50 + next_leg["duration_minutes"] > latest:
                return False
        await add(
            target,
            start,
            start + 50,
            "meal",
            "午餐 · " + (target["name"] if restaurants else "周边自行选择"),
            "按65元/人预留，菜单、营业和排队需核实；不执行订位。",
        )
        return True

    lunch_added = await add_lunch(before_booking=bool(fixed))
    if fixed:
        await maps.route(previous, fixed, req.city, req.transport)
        await add(
            fixed,
            minutes(req.booking_start),
            minutes(req.booking_end),
            "booking",
            "固定预约 · " + fixed["name"],
            "保留用户指定时段；请自行完成真实预约。",
        )
        if not lunch_added:
            await add_lunch(before_booking=False)
    await fill(min(18 * 60, end_limit), cap)
    dinner = max(now, 18 * 60)
    if dinner + 70 <= end_limit:
        restaurants = await maps.nearby(previous)
        target = restaurants[0] if restaurants else previous
        leg = await maps.route(previous, target, req.city, req.transport)
        start = dinner + leg["duration_minutes"]
        if start + 50 <= end_limit:
            await add(
                target,
                start,
                start + 50,
                "meal",
                "晚餐 · " + (target["name"] if restaurants else "周边自行选择"),
                "按65元/人预留，真实消费与营业状态待确认。",
            )
    if hotel and day <= req.hotel_nights:
        leg = await maps.route(previous, hotel, req.city, req.transport)
        start = now + leg["duration_minutes"] + 10
        if start + 20 <= end_limit:
            await add(
                hotel,
                start,
                start + 20,
                "hotel",
                "入住 / 返回 · " + hotel["name"],
                "房型、空房与房价未验证；此条是计划，不是已预订。",
            )


async def schedule(req: Requirements, data: dict, maps: MapClient) -> Itinerary:
    stops, used = [], set()
    hotel = data["hotel"]
    for day in range(1, req.days + 1):
        await schedule_day(req, data, maps, day, stops, used)
    return Itinerary(
        summary=f"基于真实高德地点与路线，为{req.party_size}人安排{req.days}天{req.city}行程。按距离与可用时间排程，保留固定预约。",
        hotel_id=hotel["id"] if hotel else None,
        stops=stops,
    )


class PlanningState(TypedDict, total=False):
    candidate: Itinerary
    skeleton: SkeletonProposal
    route_tradeoff: dict
    planning_protocol: str
    issues: list[dict]
    messages: list[ModelMessage]
    attempts: int
    error: str | None
    outcome: str | None
    information_request: PlanningInformationRequest | None
    research_rounds: int
    research_facts: list[dict]
    research_diagnostics: list[dict]
    research_requests: list[dict]
    research_search_calls: int
    research_limits: list[dict]
    facts_updated: bool
    evidence_revision_days: list[int] | None
    scope_expansion_pending: bool
    review: dict
    query_requests: list
    query_log: list[dict]
    evidence_results: list[dict]
    planning_phase: str
    assumptions: list[str]
    light_check_failed: bool
    pacing_exception_proposals: list[PacingExceptionProposal]
    required_visit_exception_proposals: list[RequiredVisitExceptionProposal]
    constraint_exceptions: list[dict]
    user_decision_request: UserDecisionRequest | None
    user_decision: dict
    check_findings: list[dict]
    revision_evidence_followup: list[dict]
    waiting_for_route_evidence: bool
    protected_days: list[int]


def model_context(value):
    """Project shared input without images, raw web text or duplicated research."""
    if isinstance(value, dict):
        duplicates = (
            {"quote", "sources"}
            if value.get("evidence_status") and value.get("citations")
            else set()
        )
        return {
            key: model_context(item)
            for key, item in value.items()
            if key
            not in {
                "photos",
                "excerpt",
                "experience_groups",
                "research_evidence",
                "research_history",
                "research_feedback",
                "research_sources",
            }
            and key not in duplicates
        }
    if isinstance(value, list):
        return [model_context(item) for item in value]
    return value


def information_issues(request: PlanningInformationRequest) -> list[dict]:
    return [
        {
            "category": "missing_fact",
            "code": "critical_information_missing",
            "place_id": need.place_id,
            "day": need.day,
            "missing_fields": need.fields,
            "message": need.question,
        }
        for need in request.needs
    ]


def deferred_openings(data, requests):
    return {
        (need["place_id"], need["day"])
        for request in requests
        for need in request["needs"]
        if need.get("defer_opening_to_user") and "opening_hours" in need["fields"]
    } | {tuple(pair) for pair in data.get("unconfirmed_openings", [])}


def pending_visit_facts(req, data, draft):
    if not draft:
        return []
    active = {
        (stop.place_id, stop.day) for stop in draft.stops if stop.kind in {"activity", "booking"}
    }
    available = {
        fact_key(fact) for fact in data.get("planning_facts", []) if usable_research_fact(fact)
    }
    return [
        {
            "place_id": place,
            "day": day,
            "field": field,
            "date": (req.date + timedelta(days=day - 1)).isoformat(),
        }
        for place, day, field in sorted(
            {tuple(key) for key in data.get("deferred_visit_facts", [])} - available
        )
        if (place, day) in active and field != "opening_hours"
    ]


def draft_route_rows(req, data, draft, maps):
    rows = route_table(req, draft, data["origin"]["id"], maps.cache)
    pending = {tuple(pair) for pair in data.get("pending_route_checks", [])}
    for row in rows:
        if row["status"] == "unknown" and (row["origin_id"], row["destination_id"]) in pending:
            row["status"] = "unavailable"
    return rows


def confirmed_closed_replacements(req, data, draft):
    if not isinstance(draft, Itinerary):
        return {}
    fixed = {data["booking"]["id"]} if data.get("booking") else set()
    fixed.update(
        data.get("constrained_places", {}).get(item.constraint_id, {}).get("id")
        for item in req.visit_constraints
        if item.fixed
    )
    closed = {
        (fact["place_id"], fact["day"])
        for fact in data.get("planning_facts", [])
        if fact["field"] == "opening_hours"
        and fact.get("closed") is True
        and usable_research_fact(fact)
    }
    # A closure applies to that day. Every allowed day must be closed before
    # replacing a visit the user could schedule on any of those days.
    allowed = {}
    for constraint in req.visit_constraints:
        place = data.get("constrained_places", {}).get(constraint.constraint_id, {}).get("id")
        if place:
            allowed.setdefault(place, set()).update(
                (place, window.day) for window in constraint.windows
            )
    replacements = {}
    for stop in draft.stops:
        original = stop.replaces_place_id
        if (
            stop.kind != "activity"
            or not original
            or original == stop.place_id
            or original in fixed
        ):
            continue
        allowed_days = allowed.get(original) or {(original, stop.day)}
        if allowed_days <= closed:
            closed_day = (
                stop.day
                if (original, stop.day) in allowed_days
                else min(day for _, day in allowed_days)
            )
            replacements[original, closed_day] = stop.place_id
    return replacements


def opening_checks(req, data, draft, requests):
    if not draft:
        return []
    deferred = deferred_openings(data, requests)
    researched_places = {
        need["place_id"]
        for need in data.get("critical_needs", [])
        if "opening_hours" in need["fields"]
    }
    deferred.update(
        (stop.place_id, stop.day) for stop in draft.stops if stop.place_id in researched_places
    )
    available = {
        (fact["place_id"], fact["day"])
        for fact in data.get("planning_facts", [])
        if fact["field"] == "opening_hours" and usable_research_fact(fact)
    }
    return [
        {
            "place_id": place_id,
            "day": day,
            "date": (req.date + timedelta(days=day - 1)).isoformat(),
            "status": "awaiting_user_confirmation",
        }
        for place_id, day in sorted(
            {
                (stop.place_id, stop.day)
                for stop in draft.stops
                if stop.kind in {"activity", "booking"}
            }
            & (deferred - available)
        )
    ]


def unresolved_critical_facts(
    output: Itinerary,
    needs: list[dict],
    facts: list[dict],
    *,
    deferred_openings=(),
    deferred_facts=(),
) -> list[dict]:
    """A fact for one date cannot silently follow a venue to a different date."""
    fields_by_place = {}
    for need in needs:
        fields_by_place.setdefault(need["place_id"], set()).update(
            field for field in need["fields"] if field != "ticket_availability"
        )
    available = {
        (fact["place_id"], fact["day"], fact["field"])
        for fact in facts
        if usable_research_fact(fact)
    }
    issues, counters = [], {}
    for stop in output.stops:
        counters[stop.day] = counters.get(stop.day, 0) + 1
        if stop.kind not in ("activity", "booking"):
            continue
        missing = sorted(
            field
            for field in fields_by_place.get(stop.place_id, set())
            if (stop.place_id, stop.day, field) not in available
            and (stop.place_id, stop.day, field) not in deferred_facts
            and not (field == "opening_hours" and (stop.place_id, stop.day) in deferred_openings)
        )
        if missing:
            issues.append(
                {
                    "category": "missing_fact",
                    "code": "critical_fact_date_missing",
                    "day": stop.day,
                    "stop_number": counters[stop.day],
                    "place_id": stop.place_id,
                    "missing_fields": missing,
                    "message": f"第{stop.day}天第{counters[stop.day]}站仍缺当日关键资料："
                    f"{'、'.join(FIELD_NAMES[field] for field in missing)}。"
                    "其他日期的资料不能沿用；本轮不再自动补查，请核对信息或调整要求。",
                }
            )
    return issues


async def preflight_transfers(req: Requirements, data: dict, maps: MapClient) -> list[dict]:
    """Check necessary travel bounds only between user-fixed commitments."""
    fixed = {}

    def add(place, window, constraint_id):
        key = (window.day, window.start_time, window.end_time, place["id"])
        item = fixed.setdefault(key, {"place": place, "window": window, "constraint_ids": []})
        item["constraint_ids"].append(constraint_id)

    for constraint in req.visit_constraints:
        if constraint.fixed:
            add(
                data["constrained_places"][constraint.constraint_id],
                constraint.windows[0],
                constraint.constraint_id,
            )
    if data.get("booking"):
        add(
            data["booking"],
            TimeWindow(day=req.booking_day, start_time=req.booking_start, end_time=req.booking_end),
            "booking",
        )
    issues = []
    for day in range(1, req.days + 1):
        commitments = sorted(
            (item for key, item in fixed.items() if key[0] == day),
            key=lambda item: item["window"].start_time,
        )
        if not commitments:
            continue
        origin = (
            data["origin"]
            if not 2 <= day <= req.hotel_nights + 1
            else data.get("hotel")
            if req.hotel_id
            else None
        )
        previous = origin if "start_time" in req.strict_preferences else None
        departure, ids = req.start_time, ["daily_departure"]
        for item in commitments:
            target, window = item["place"], item["window"]
            if previous:
                leg = await maps.route(previous, target, req.city, req.transport)
                travel = leg["duration_minutes"]
                if minutes(departure) + travel > minutes(window.start_time):
                    issues.append(
                        {
                            "category": "hard_conflict",
                            "code": "fixed_connection_unreachable",
                            "constraint_ids": ids + item["constraint_ids"],
                            "day": day,
                            "place_ids": [previous["id"], target["id"]],
                            "expected": {"earliest_departure": departure, "travel_minutes": travel},
                            "actual": {"fixed_start": window.start_time},
                            "source": leg.get("source"),
                            "queried_at": leg.get("queried_at"),
                            "message": f"第{day}天从{previous['name']}最早{departure}出发，到{target['name']}地图需{travel}分钟，"
                            f"赶不上用户固定的{window.start_time}预约。请确认调整出发或预约要求。",
                        }
                    )
            previous, departure, ids = target, window.end_time, item["constraint_ids"]
    return issues


def user_edit_base(req: Requirements, previous_plan: dict | None) -> Itinerary | None:
    """Use a saved itinerary when its trip dates and lodging structure still fit."""
    if not previous_plan or not previous_plan.get("revision_request"):
        return None
    try:
        draft = Itinerary.model_validate(previous_plan.get("itinerary"))
    except ValidationError:
        return None
    old = previous_plan.get("requirements") or {}
    nights = old.get("nights")
    if nights is None:
        nights = old.get("days", req.days) - 1 if old.get("days") else req.hotel_nights
    if (
        old.get("days", req.days) != req.days
        or str(old.get("date", req.date)) != req.date.isoformat()
        or nights != req.hotel_nights
        or any(stop.day > req.days for stop in draft.stops)
        or bool(draft.hotel_id) != bool(req.hotel_nights)
        or (req.hotel_id and req.hotel_nights and req.hotel_id != draft.hotel_id)
    ):
        return None
    return draft


async def run_planning_graph(
    agent: Agent,
    req: Requirements,
    maps: MapClient,
    data: dict,
    trace: list[dict],
    previous_plan: dict | None,
    settings: Settings,
    usage: RunUsage,
    research_context: dict | None = None,
    *,
    researcher=None,
    review_session,
    progress: dict | None = None,
    on_draft=None,
    recorder=None,
    continuation: PlanningContinuation | None = None,
    assist_models=None,
) -> PlanningState:
    # This in-process snapshot survives a node exception so a failed draft can
    # be stored with the candidate result. It is not a LangGraph checkpoint.
    progress = {} if progress is None else progress
    edit_base = None if continuation else user_edit_base(req, previous_plan)
    edit_context = (
        {key: value for key, value in previous_plan.items() if key != "route_table"}
        if previous_plan
        else None
    )
    trip_days = set(range(1, req.days + 1))

    def record(update):
        progress.update(update)
        return update

    def check_protected_days(candidate, days):
        if edit_base is not None and (
            [stop for stop in candidate.stops if stop.day in days]
            != [stop for stop in edit_base.stops if stop.day in days]
        ):
            raise DraftPatchError("修改涉及用户明确要求保留的日期，已保留上一份草稿。")

    executor = None
    assist = (
        AssistSession(assist_models, settings, req, usage, recorder, trace)
        if assist_models
        else None
    )
    if assist:
        if continuation:
            assist.history.extend(continuation.assist_suggestions)
        progress["assist_suggestions"] = assist.history
    checker = (
        SemanticCheckSession(assist_models["checker"], settings, usage, recorder, trace)
        if assist_models and "checker" in assist_models
        else None
    )
    checked_semantics = set()
    revision_followups_seen = set()
    semantic_checks = []
    check_decision_turn_used = False
    progress["semantic_checks"] = semantic_checks
    advisory_weather = {}
    repeated = {}
    checked = set()
    compared_hotel_anchors = set()
    delivered_meal_decisions = set()
    reported_unresolved_places = set()
    replacement_baseline = None
    research_attempts = dict(continuation.search_attempts) if continuation else {}
    reused_sources = set()
    informed_limits = {fact_key(item): item for item in continuation.limits} if continuation else {}
    saved_plan = previous_plan or {}
    carried_facts = saved_plan.get("research_facts", saved_plan.get("user_facts", []))
    supplied_keys = {
        fact_key(fact)
        for fact in (continuation.facts if continuation else carried_facts)
        if fact.get("evidence_status") == "user_reported"
    }

    def limit_for(key):
        return (
            "user_fact_supplied" if key in supplied_keys else research_limit(key, research_attempts)
        )

    def research_sources():
        return list(
            {
                (snapshot["place_id"], snapshot["day"], source["url"]): {
                    "place_id": snapshot["place_id"],
                    "day": snapshot["day"],
                    "date": snapshot["date"],
                    "title": source["title"],
                    "url": source["url"],
                }
                for snapshot in progress.get("research_sources", [])
                for source in snapshot["sources"]
            }.values()
        )

    def draft_identity(draft):
        return {
            "hotel_id": draft.hotel_id,
            "stops": [
                s.model_dump(
                    include={
                        "day",
                        "place_id",
                        "replaces_place_id",
                        "start_time",
                        "end_time",
                        "kind",
                        "transfer",
                    }
                )
                for s in draft.stops
            ],
        }

    def known_places():
        return {
            pid: place
            for pid, place in maps.places.items()
            if executor is not None and pid in executor.allowed_place_ids
        }

    def assist_context(snapshot, state):
        timed = isinstance(snapshot, Itinerary)
        routes = (
            draft_route_rows(req, data, snapshot, maps)
            if timed
            else route_table(req, snapshot, data["origin"]["id"], maps.cache)
        )
        weather = data.get("weather_forecast", {})
        facts = model_context(data.get("planning_facts", []))
        hotel_routes = hotel_comparisons(req, snapshot, data["hotels"], maps.cache)
        evidence = {
            "weather": weather,
            "hotels": hotel_routes,
            "requirements": fingerprint(req.model_dump(mode="json")),
            "draft": fingerprint(snapshot.model_dump(mode="json")),
            **{"route-" + fingerprint(row): row for row in routes},
            **{"fact-" + fingerprint(fact): fact for fact in facts},
        }
        places = known_places()
        relevant = {stop.place_id for stop in snapshot.stops}
        relevant.add(data["origin"]["id"])
        return {
            "requirements": req.model_dump(mode="json"),
            "revision_request": (previous_plan or {}).get("revision_request"),
            "stage": "timed" if timed else "skeleton",
            "snapshot": fingerprint(snapshot.model_dump(mode="json")),
            "draft": snapshot.model_dump(
                mode="json", exclude={"assist_requests", "query_requests", "information_needs"}
            ),
            "places": packet_context([places[p] for p in sorted(relevant) if p in places]),
            "weather": weather,
            "facts": facts,
            "routes": routes,
            "evidence": evidence,
            "program_issues": model_context(state.get("issues", [])),
            "previous_suggestions": [
                {
                    key: row[key]
                    for key in (
                        "action",
                        "targets",
                        "alternatives",
                        "change",
                        "status",
                        "decision_reason",
                    )
                    if key in row
                }
                for row in assist.history
            ],
        }

    async def forecast_for_advisor(place_id):
        if place_id not in known_places():
            return {"status": "unknown_place"}
        place = maps.places[place_id]
        prefetched = data.get("weather_forecast", {})
        if place_id == data["origin"]["id"] or (
            place.get("adcode") and place["adcode"] == prefetched.get("adcode")
        ):
            return prefetched
        key = place.get("adcode") or place_id
        if key not in advisory_weather:
            advisory_weather[key] = await trip_weather(req, place, maps)
        return advisory_weather[key]

    def launch_assist(requests, snapshot, state):
        if isinstance(snapshot, Itinerary):
            requests = [request for request in requests if request.role == "constraint"]
        if assist and requests:
            assist.launch(
                requests, snapshot, assist_context(snapshot, state), executor, forecast_for_advisor
            )

    async def save_draft(state, phase):
        if on_draft and state.get("candidate"):
            await on_draft(
                {
                    "draft": state["candidate"].model_dump(mode="json"),
                    "phase": phase,
                    "places": list(known_places().values()),
                    "route_table": draft_route_rows(req, data, state["candidate"], maps),
                    "query_log": state.get("query_log", []),
                    "query_requests": [
                        q.model_dump(mode="json") if hasattr(q, "model_dump") else q
                        for q in state.get("query_requests", [])
                    ],
                    "issues": state.get("issues", []),
                    "research_sources": progress.get("research_sources", []),
                    "pending_information": state.get("information_request").model_dump(mode="json")
                    if state.get("information_request")
                    else None,
                    "assumptions": state.get("assumptions", []),
                    **({"assist_suggestions": assist.history.copy()} if assist else {}),
                }
            )

    async def preflight(_: PlanningState) -> dict:
        issues = preflight_requirements(req)
        trace.append(
            {
                "event": "preflight",
                "detail": "；".join(i["message"] for i in issues)
                or "已声明硬条件预检通过，继续核实地点",
            }
        )
        initial = {
            "attempts": 0,
            "query_requests": [],
            "query_log": [],
            "evidence_results": [],
            "planning_phase": "first_draft",
            "assumptions": [],
            "research_rounds": 0,
            "research_facts": carried_facts,
            "research_diagnostics": [],
            "research_requests": [],
            "research_sources": (
                continuation.research_sources
                if continuation
                else (previous_plan or {}).get("research_sources", [])
            ),
            "research_search_calls": 0,
            "facts_updated": False,
            "review": {"version": 1, "status": "pending"},
            "issues": issues,
            "outcome": "needs_user_decision" if issues else None,
        }
        if continuation and not issues:
            initial.update(
                candidate=continuation.draft,
                planning_phase="revision",
                facts_updated=True,
                research_facts=continuation.facts,
                research_requests=continuation.requests,
                research_diagnostics=continuation.diagnostics,
                research_limits=continuation.limits,
                evidence_results=list(continuation.query_results.values()),
            )
            if continuation.new_facts and all(
                f["field"] == "ticket_availability" for f in continuation.new_facts
            ):
                initial["evidence_revision_days"] = sorted(
                    {f["day"] for f in continuation.new_facts}
                )
        elif edit_base is not None and not issues:
            initial.update(candidate=edit_base, planning_phase="revision")
        return record(initial)

    async def prepare_evidence(_: PlanningState) -> dict:
        nonlocal executor
        try:
            data.update(await prepare(req, maps, trace))
        except PlaceUnresolved as exc:
            if not settings.evidence_first:
                raise
            return record(
                {
                    "outcome": "needs_information",
                    "issues": [
                        {
                            "category": "missing_fact",
                            "code": "place_identity_unconfirmed",
                            "message": str(exc),
                        }
                    ],
                }
            )
        if research_context:
            data["experience_groups"] = research_context["experience_groups"]
            groups = {
                member: group["group_id"]
                for group in data["experience_groups"]
                for member in group["members"]
            }
            data["selected_attraction_research"] = {
                **{
                    key: value
                    for key, value in research_context.items()
                    if key not in ("selected", "experience_groups")
                },
                "selected": [
                    {**place, "experience_group": groups[place["place_id"]]}
                    for place in research_context["selected"]
                ],
            }
            trace.append(
                {
                    "event": "research_context",
                    "detail": f"复用{len(research_context['selected'])}个已选地点的资料快照；未重新检索网页",
                }
            )
        if previous_plan and previous_plan.get("revision_request"):
            for place in previous_plan["places"]:
                maps.places.setdefault(place["id"], place)
            data["planning_facts"] = carried_facts
            data["unconfirmed_openings"] = previous_plan.get("unconfirmed_openings", [])
        if continuation:
            for place in continuation.places:
                maps.places.setdefault(place["id"], place)
            for key, entry in continuation.query_results.items():
                if key[0] == "route":
                    maps.cache.setdefault(key[1:], entry["data"])
            data["planning_facts"] = continuation.facts
            data["critical_needs"] = continuation.critical_needs
            trace.append(
                {"event": "user_facts", "detail": "从已保存草稿继续，使用用户补充的资料。"}
            )
        executor = QueryExecutor(req, maps, trace)
        if continuation:
            executor.cache.update(continuation.query_results)
        resolved = {**data.get("constrained_places", {}), "booking": data.get("booking")}
        issues = preflight_requirements(req, resolved)
        if not issues:
            issues = await preflight_transfers(req, data, maps)
        if issues:
            trace.append({"event": "hard_conflict", "detail": "已核实地点对应的固定要求互斥"})
        else:
            weather = await trip_weather(req, data["origin"], maps)
            data["weather_forecast"] = weather
            trace.append(
                {
                    "event": "weather",
                    "status": weather["status"],
                    "covered_days": len(weather["days"]),
                }
            )
        return record({"issues": issues, "outcome": "needs_user_decision" if issues else None})

    async def propose_skeleton(_: PlanningState) -> dict:
        record({"planning_protocol": "evidence_first"})
        issues = []
        for _attempt in range(2):
            if settings.max_requests is not None and usage.requests >= settings.max_requests:
                break
            trace.append({"event": "agent", "role": "planner", "phase": "skeleton"})
            prompt = {
                "task": "skeleton",
                "requirements": {**req.model_dump(mode="json"), "hotel_nights": req.hotel_nights},
                "queried_data": packet_context(model_context(data)),
                "known_places": packet_context(list(known_places().values())),
                "validation_issues": issues,
            }
            if edit_context and edit_context.get("itinerary"):
                prompt["previous_plan"] = model_context(edit_context)
            with recorder.stage("skeleton") if recorder else nullcontext():
                response = await agent.run(
                    json.dumps(prompt, ensure_ascii=False),
                    instructions=SKELETON_INSTRUCTIONS
                    + (SKELETON_ASSIST_INSTRUCTIONS if assist else ""),
                    output_type=ToolOutput(SkeletonProposal, name="plan_skeleton", strict=False),
                    usage=usage,
                    usage_limits=UsageLimits(request_limit=settings.max_requests),
                    model_settings=settings.generation_settings("planner"),
                )
            skeleton = response.output
            issues = check_draft_identity(req, skeleton, known_places(), data["hotels"])
            visits = [stop for stop in skeleton.stops if stop.kind in {"activity", "booking"}]
            positions = {(stop.place_id, stop.day) for stop in visits}
            required = {place["id"] for place in data["must_visit"]}
            missing = required - {stop.place_id for stop in visits}
            for place_id in sorted(missing):
                issues.append(
                    {"code": "must_visit", "place_id": place_id, "message": "骨架遗漏必去"}
                )
            for constraint in req.visit_constraints:
                place_id = data["constrained_places"][constraint.constraint_id]["id"]
                if not any(
                    stop.place_id == place_id
                    and stop.duration_minutes >= constraint.min_duration_minutes
                    and any(
                        window.day == stop.day
                        and stop.duration_minutes
                        <= minutes(window.end_time) - minutes(window.start_time)
                        for window in constraint.windows
                    )
                    and (not constraint.fixed or stop.kind == "booking")
                    for stop in visits
                ):
                    issues.append(
                        {
                            "code": "visit_window",
                            "place_id": place_id,
                            "message": "保留必去日期和停留下限",
                        }
                    )
            booking = data["booking"]
            if booking and not any(
                stop.place_id == booking["id"]
                and stop.day == req.booking_day
                and stop.kind == "booking"
                for stop in visits
            ):
                issues.append(
                    {"code": "booking", "message": "骨架必须保留用户指定的预约地点和日期"}
                )
            if any(
                (stop := next((s for s in reversed(skeleton.stops) if s.day == day), None)) is None
                or stop.kind != "hotel"
                for day in range(1, req.hotel_nights + 1)
            ):
                issues.append({"code": "hotel_return", "message": "每个过夜日必须以所选酒店收尾"})
            if any(
                (need.place_id, need.day) not in positions for need in skeleton.information_needs
            ):
                issues.append(
                    {"code": "invalid_research_scope", "message": "只查骨架中的景点或预约"}
                )
            if not issues:
                launch_assist(skeleton.assist_requests, skeleton, {})
                return record({"skeleton": skeleton, "planning_protocol": "evidence_first"})
            trace.append({"event": "skeleton_validation", "issues": issues})
        return record(
            {"issues": issues, "outcome": "incomplete", "error": "未取得满足已知要求的行程骨架。"}
        )

    async def propose(state: PlanningState) -> dict:
        nonlocal replacement_baseline
        if settings.max_requests is not None and usage.requests >= settings.max_requests:
            return record(
                {"outcome": "incomplete", "error": "模型轮次预算已用完，已保留当前草稿与证据。"}
            )
        phase = "first_draft" if not state.get("candidate") else "revision"
        skeleton = state.get("skeleton") if phase == "first_draft" else None
        source_draft = state.get("candidate") or skeleton
        suggestions = (
            await assist.take(
                source_draft, assist_context(source_draft, state), executor, decision_point=phase
            )
            if assist and source_draft and assist.tasks
            else []
        )
        hotel_ids = {hotel["id"] for hotel in data["hotels"]}
        for place_id in {
            ref["place_id"] for row in suggestions for ref in row["alternatives"]
        } & executor.advice_hotels.keys() - hotel_ids:
            data["hotels"].append(executor.advice_hotels[place_id])
        prompt = {
            "task": phase,
            "requirements": {**req.model_dump(mode="json"), "hotel_nights": req.hotel_nights},
            "queried_data": packet_context(
                model_context(
                    {key: value for key, value in data.items() if key != "planning_facts"}
                )
            ),
            "known_places": packet_context(list(known_places().values())),
            "revision_request": (previous_plan or {}).get("revision_request"),
            "previous_plan": model_context(edit_context) if phase == "first_draft" else None,
            "draft": state["candidate"].model_dump(mode="json") if state.get("candidate") else None,
            "evidence_results": state.get("evidence_results", []),
            "planning_facts": model_context(data.get("planning_facts", [])),
            "available_research_sources": research_sources(),
            "research_feedback": state.get("research_diagnostics", []),
            "research_limits": state.get("research_limits", []),
            "opening_checks": opening_checks(
                req, data, state.get("candidate") or skeleton, state.get("research_requests", [])
            ),
            "pending_visit_facts": pending_visit_facts(
                req, data, state.get("candidate") or skeleton
            ),
            "validation_issues": model_context(
                [
                    {**issue, "issue_id": issue_reference(issue)}
                    if issue["code"] in DECISION_ISSUE_CODES
                    else issue
                    for issue in state.get("issues", [])
                ]
            ),
            "instruction": "按本轮输出合同提交行程、结构化查询清单、关键补查需求和暂定假设。"
            "仅根据已提供证据修订；普通工具不可直接调用。查询用明确起点/终点/交通方式，"
            "资料问题关联具体用户要求。纯介绍性未知放assumptions。"
            "已查询结果不要反复索取。首稿允许拟定时刻，营业和预订未知必须保留未知。",
        }
        if phase == "first_draft":
            prompt["instruction"] = (
                "先交完整初稿与结构化查询清单、关键补查问题、暂定假设。"
                "使用已有证据，未知路线可暂估并列查询，不声称已核实。"
                "检查已知硬要求、地点身份、日期和基础时间结构后提交；"
                "不为软目标小幅偏离反复优化，说明简短。"
            )
            if skeleton:
                prompt.update(
                    skeleton=skeleton.model_dump(
                        mode="json", exclude={"query_requests", "information_needs"}
                    ),
                    skeleton_routes=route_table(req, skeleton, data["origin"]["id"], maps.cache),
                    hotel_comparisons=hotel_comparisons(req, skeleton, data["hotels"], maps.cache),
                    instruction="依据已查的路线和资料，提交第一份带具体时刻的完整行程。",
                )
                if state.get("route_tradeoff"):
                    prompt["route_tradeoff"] = state["route_tradeoff"]
        elif continuation:
            prompt["instruction"] += (
                "从当前候选草稿接续。planning_facts中user_reported是用户对指定地点及日期提供的资料，"
                "直接用于相应字段，不重复补查，优先保留未受影响的安排。"
                "若当天必须预约，注明预约入口（已知时）、拟定入场时段、预约成功后才执行；"
                "余票与预约完成情况仍未知，不能写成用户已预约。"
            )
        if phase == "revision" and req.hotel_nights and not req.hotel_id:
            hotel_ids = {hotel["id"] for hotel in data["hotels"]}
            prompt["hotel_route_evidence"] = [
                {
                    "origin_id": origin_id,
                    "destination_id": destination_id,
                    "transport": transport,
                    "mode": route["mode"],
                    "duration_minutes": route["duration_minutes"],
                }
                for (origin_id, destination_id, transport), route in maps.cache.items()
                if origin_id in hotel_ids or destination_id in hotel_ids
            ]
            prompt["hotel_comparisons"] = hotel_comparisons(
                req, state["candidate"], data["hotels"], maps.cache
            )
        if phase == "revision":
            prompt["instruction"] += (
                "结合本轮validation_issues、route_table与planning_facts一次修订。"
                "根据实际影响决定保留原安排、交用户核实、调时段或换站。"
                "必去与已选优先保留；一个允许日期闭馆时，改到其他允许日期。"
                "普通必去实在保不住时可提交明确的本次替代例外；固定预约约束仍生效。"
            )
            prompt["route_table"] = draft_route_rows(req, data, state["candidate"], maps)
            prompt["ticket_status"] = ticket_status(state["candidate"])
            if state.get("pacing_exception_proposals"):
                prompt["prior_pacing_exception_proposals"] = [
                    item.model_dump(mode="json") for item in state["pacing_exception_proposals"]
                ]
            if state.get("required_visit_exception_proposals"):
                prompt["prior_required_visit_exceptions"] = [
                    item.model_dump(mode="json")
                    for item in state["required_visit_exception_proposals"]
                ]
        if suggestions:
            prompt["assist_suggestions"] = suggestions
        if findings := state.get("check_findings"):
            prompt["check_findings"] = findings
            prompt["instruction"] += (
                "核对检查意见，自行决定采纳、保留或请用户选择。在check_decision_reason写明决定和依据。"
            )
        if settings.evidence_first:
            prompt["instruction"] += (
                "程序会由站序补查缺失的实际相邻路段。"
                "查询清单可指定交通方式或查备选线路；核对已知不足的路段，再决定时刻和站点。"
                "路线查不到时换走法、调整时间或换站，并核实新路线。未知耗时不能视为已通过。"
            )
        # Repairs use evidence days as hints. An explicit edit always uses a
        # patch, including when the model must infer the dates from the request.
        issues = state.get("issues", [])
        affected = [
            set(
                ([issue["day"]] if "day" in issue else [])
                + issue.get("related_days", [])
                + issue.get("required_days", [])
            )
            for issue in issues
        ]
        evidence_days = state.get("evidence_revision_days")
        days = set()
        if (
            phase == "revision"
            and all(group and group <= trip_days for group in affected)
            and (not state.get("facts_updated") or evidence_days is not None)
        ):
            days = set(evidence_days or ()).union(*affected)
        scoped = bool(days) or edit_base is not None
        if scoped:
            prompt["revision_days"] = sorted(days)
            prompt["hotel_revision_days"] = sorted(hotel_revision_days(req))
        if edit_base is not None:
            prompt["original_requirements"] = (previous_plan or {}).get("requirements")
            prompt["protected_days"] = state.get("protected_days", [])
            output_contract = UserEditRevision
        else:
            output_contract = ScopedRevision if scoped else DraftProposal
        batch = None
        if phase == "revision" and settings.evidence_first and assist:
            prompt["revision_evidence_followup"] = state.get("revision_evidence_followup", [])
            batch = RevisionBatch(
                agent, req, source_draft, days, prompt, settings, usage, recorder, trace
            )
        trace.append(
            {
                "event": "agent",
                "role": "planner",
                "phase": phase,
                **({"revision_days": sorted(days)} if days else {}),
                "detail": "规划Agent先交草稿和查询清单"
                if phase == "first_draft"
                else "规划Agent根据最新草稿、证据和具体问题修订",
            }
        )
        try:
            with recorder.stage(phase) if recorder else nullcontext():
                response = await agent.run(
                    json.dumps(
                        batch.evidence.compact(prompt) if batch else prompt, ensure_ascii=False
                    ),
                    instructions=planner_instructions(phase, scoped=scoped)
                    + (USER_EDIT_INSTRUCTIONS if edit_base is not None else "")
                    + (
                        REVISION_ROUTE_COMPARISON
                        if phase == "revision" and settings.evidence_first
                        else ""
                    )
                    + (TIMED_DRAFT_EVIDENCE if skeleton else "")
                    + (PLANNER_ASSIST_INSTRUCTIONS if assist else "")
                    + (REVISION_DISPATCH_INSTRUCTIONS if batch else ""),
                    output_type=ToolOutput(
                        output_contract,
                        name="draft_proposal",
                        strict=False,
                    ),
                    usage=usage,
                    usage_limits=UsageLimits(request_limit=settings.max_requests),
                    model_settings=settings.generation_settings("planner"),
                    toolsets=[batch.toolset] if batch else None,
                )
        except UsageLimitExceeded:
            return record(
                {"outcome": "incomplete", "error": "模型轮次预算已用完，当前草稿未通过完整流程。"}
            )
        finally:
            if batch:
                await batch.close()
        output = response.output
        base = state.get("candidate")
        try:
            if output.revision_batch_id:
                if not batch:
                    raise DraftPatchError("本轮没有可供复核的子规划结果。")
                base = batch.reviewed_base(output.revision_batch_id)
        except DraftPatchError as exc:
            return record({"outcome": "incomplete", "error": str(exc)})
        if findings:
            for item in findings:
                item["planner_decision_reason"] = output.check_decision_reason
        if isinstance(output, ScopedRevision):
            try:
                allowed_days = days or trip_days
                extra = linked_revision_days(
                    req,
                    base,
                    output.patch,
                    allowed_days,
                    output.scope_reason,
                    output.additional_revision_days,
                )
                if extra:
                    trace.append(
                        {
                            "event": "revision_scope_expanded",
                            "days": sorted(days | extra),
                            "detail": output.scope_reason,
                        }
                    )
                    if (
                        not output.patch.days
                        and output.patch.hotel_id is None
                        and output.patch.summary is None
                    ):
                        # Old replies may request a wider scope without a patch.
                        return record(
                            {
                                "evidence_revision_days": sorted(days | extra),
                                "scope_expansion_pending": True,
                            }
                        )
                candidate = apply_itinerary_patch(req, base, output.patch, allowed_days | extra)
            except DraftPatchError as exc:
                return record({"outcome": "incomplete", "error": str(exc)})
        else:
            candidate = output.draft
        previous = replacement_baseline or state.get("candidate") or skeleton
        candidate = carry_closed_visit_replacements(candidate, previous)
        protected_days = set(state.get("protected_days", []))
        if isinstance(output, UserEditRevision):
            protected_days.update(output.protected_days)
            try:
                if protected_days - trip_days:
                    raise DraftPatchError("保留日期超出本次行程，已保留上一份草稿。")
                check_protected_days(candidate, protected_days)
                if conflict := output.scope_conflict:
                    if (
                        conflict.day not in protected_days
                        or candidate != source_draft
                        or output.query_requests
                        or output.information_needs
                    ):
                        raise DraftPatchError("请保留当前草稿，并指出确需调整的受保护日期。")
                    update = record(
                        {
                            "outcome": "needs_user_decision",
                            "error": None,
                            "protected_days": sorted(protected_days),
                            "user_decision": conflict.model_dump(mode="json"),
                        }
                    )
                    await save_draft({**state, **update}, phase)
                    return update
            except DraftPatchError as exc:
                return record({"outcome": "incomplete", "error": str(exc)})
        visit_proposals = output.required_visit_exceptions
        issues = draft_issues(candidate, visit_proposals)
        visit_exemptions = {
            row["original_place_id"] for row in required_visit_rows(candidate, visit_proposals)
        }
        decisions = {decision.suggestion_id: decision for decision in output.assist_decisions}
        for row in suggestions:
            decision = decisions.get(row["suggestion_id"])
            row["status"] = "not_selected"
            if decision:
                row["decision_reason"] = decision.reason
                if decision.action == "decline":
                    row["status"] = "declined"
                else:
                    row["status"] = (
                        "adopted"
                        if not issues and advice_applied(row, source_draft, candidate)
                        else "not_applied"
                    )
        if not issues:
            replacement_baseline = candidate
        submitted_needs = output.information_needs
        web_needs = researchable_needs(submitted_needs, state.get("research_requests", []))
        request = (
            PlanningInformationRequest(
                needs=web_needs,
                reason="；".join(n.question for n in web_needs)[:500],
            )
            if web_needs
            else None
        )
        update = {
            "candidate": candidate,
            "pacing_exception_proposals": output.pacing_exception_proposals,
            "required_visit_exception_proposals": visit_proposals,
            "constraint_exceptions": [],
            "check_findings": [],
            "user_decision_request": (
                decision
                if (decision := output.user_decision_request)
                and decision.matches(state.get("issues", []))
                else None
            ),
            "query_requests": output.query_requests,
            "assumptions": output.assumptions,
            "information_request": request,
            "issues": issues,
            "facts_updated": False,
            "evidence_revision_days": None,
            "scope_expansion_pending": False,
            "protected_days": sorted(protected_days),
            "revision_evidence_followup": (
                batch.approved_followup(output, revision_followups_seen) if batch else []
            ),
            "waiting_for_route_evidence": (
                phase == "revision"
                and candidate == source_draft
                and any(
                    query.kind == "route"
                    and (
                        isinstance(output, UserEditRevision)
                        or settings.evidence_first
                        and query.purpose == "route_comparison"
                    )
                    for query in output.query_requests
                )
            ),
            "outcome": None,
            "planning_phase": phase,
        }
        proposed_exceptions = {
            (item.day, item.limit_field) for item in output.pacing_exception_proposals
        }
        if (
            state.get("candidate")
            and state.get("issues")
            and not state.get("facts_updated")
            and draft_identity(candidate) == draft_identity(state["candidate"])
        ):
            update["issues"] = update["issues"] + [
                i
                for i in state["issues"]
                if i.get("category") == "draft_error"
                and i.get("code")
                not in {"query_failed", "route_queries_missing", "route_unavailable"}
                and not (i.get("code") == "must_visit" and i.get("place_id") in visit_exemptions)
                and not (eligible_pacing_issue(i) and (i["day"], i["code"]) in proposed_exceptions)
                and not any(
                    (i.get("code"), i.get("place_id"), i.get("day"))
                    == (current.get("code"), current.get("place_id"), current.get("day"))
                    for current in update["issues"]
                )
            ]
        if output.information_needs:
            raw_request = PlanningInformationRequest(
                needs=output.information_needs,
                reason="；".join(n.question for n in output.information_needs)[:500],
            )
            update["research_requests"] = state.get("research_requests", []) + [
                raw_request.model_dump(mode="json")
            ]
            if any(n.place_id not in known_places() or n.day > req.days for n in submitted_needs):
                update.update(
                    outcome="incomplete",
                    error="补查请求包含未核实地点或旅行范围外日期，未执行研究。",
                    issues=[
                        {
                            "category": "missing_fact",
                            "code": "invalid_research_scope",
                            "message": "补查地点和日期必须属于本次已知旅行范围。",
                        }
                    ],
                )
        if output.research_rejections:
            latest = {fact_key(fact): fact for fact in data.get("planning_facts", [])}
            rejected, diagnostics = [], []
            for rejection in output.research_rejections:
                key = rejection.place_id, rejection.day, rejection.field
                fact = latest.get(key)
                if not (
                    fact
                    and fact.get("evidence_status") == "web_reported"
                    and usable_research_fact(fact)
                ):
                    continue
                unknown = {
                    **fact,
                    "status": "unknown",
                    "evidence_status": "unknown",
                    "date_scope": None,
                    "value": "",
                    "quote": "",
                    "source_ids": [],
                    "sources": [],
                    "citations": [],
                    "queried_at": None,
                    "windows": [],
                    "closed": None,
                    "last_admission": None,
                    "reservation_required": None,
                }
                latest[key] = unknown
                rejected.append(unknown)
                diagnostics.append(
                    diagnostic(
                        fact, "planning", "planner_rejected", rejection.reason, origin="model"
                    )
                )
                if key in informed_limits:
                    informed_limits[key] = {**informed_limits[key], "fact_available": False}
            if rejected:
                rejected_keys = {fact_key(fact) for fact in rejected}
                update["issues"] = [
                    issue
                    for issue in update["issues"]
                    if issue.get("evidence_status") != "web_reported"
                    or (issue.get("place_id"), issue.get("day"), issue.get("field"))
                    not in rejected_keys
                ]
                data["planning_facts"] = list(latest.values())
                update["research_facts"] = state["research_facts"] + rejected
                update["research_diagnostics"] = state.get("research_diagnostics", []) + diagnostics
                update["research_limits"] = list(informed_limits.values())
        record(update)
        await save_draft({**state, **update}, phase)
        if not update["issues"] and not update["outcome"]:
            requests = output.assist_requests
            latest = {**state, **update}
            if assist and not assist.initial_attempted:
                assist.initial_attempted = True
                question = (
                    "首稿只核对跨天住宿、行李与离城的衔接遗漏，以及用户已确认事实和站点备注的冲突。"
                )
                request = assist.full_constraint_request(candidate, question)
                assist.launch(
                    [request],
                    candidate,
                    assist_context(candidate, latest),
                    executor,
                    forecast_for_advisor,
                    stage="initial_precheck",
                )
            launch_assist(requests, candidate, latest)
        return update

    def carry_closed_visit_replacements(draft, previous):
        closed_ids = {
            fact["place_id"]
            for fact in data.get("planning_facts", [])
            if fact["field"] == "opening_hours"
            and fact.get("closed") is True
            and usable_research_fact(fact)
        }
        if previous is None or not closed_ids:
            return draft
        previous_visits = {
            stop.place_id: stop for stop in previous.stops if stop.kind == "activity"
        }
        current_ids = {stop.place_id for stop in draft.stops if stop.kind == "activity"}
        dropped = [stop for place, stop in previous_visits.items() if place not in current_ids]
        roots = {
            place: getattr(stop, "replaces_place_id", None) or place
            for place, stop in previous_visits.items()
        }
        fresh = [
            stop
            for stop in draft.stops
            if stop.kind == "activity"
            and stop.place_id not in previous_visits
            and not stop.replaces_place_id
        ]
        claimed = {
            roots.get(stop.replaces_place_id, stop.replaces_place_id)
            for stop in draft.stops
            if stop.replaces_place_id
        }
        dropped = [stop for stop in dropped if roots[stop.place_id] not in claimed]
        inferred = {}
        for day in sorted({stop.day for stop in dropped}):
            removed = [stop for stop in dropped if stop.day == day]
            added = [stop for stop in fresh if stop.day == day]
            if len(removed) == len(added) == 1:
                inferred[added[0].place_id] = roots[removed[0].place_id]
        if len(dropped) == len(fresh) == 1:
            inferred[fresh[0].place_id] = roots[dropped[0].place_id]
        stops = []
        for stop in draft.stops:
            original = stop.replaces_place_id
            if stop.kind == "activity":
                original = (
                    roots.get(original, original)
                    if original
                    else (inferred.get(stop.place_id) or roots.get(stop.place_id))
                )
                if original == stop.place_id or original not in closed_ids:
                    original = None
            stops.append(
                stop.model_copy(update={"replaces_place_id": original})
                if original != stop.replaces_place_id
                else stop
            )
        return draft.model_copy(update={"stops": stops})

    def required_visit_rows(draft, proposals):
        constrained = {place["id"] for place in data.get("constrained_places", {}).values()}
        if data.get("booking"):
            constrained.add(data["booking"]["id"])
        ordinary = {
            place["id"]: place["name"]
            for place in data.get("must_visit", [])
            if place["id"] not in constrained
        }
        visits = {stop.place_id for stop in draft.stops if stop.kind in {"activity", "booking"}}
        alternatives = {
            (stop.day, stop.place_id) for stop in draft.stops if stop.kind == "activity"
        }
        closed = confirmed_closed_replacements(req, data, draft)
        by_origin = {}
        for proposal in proposals:
            original = proposal.original_place_id
            target = proposal.replacement_place_id
            if (
                original in ordinary
                and original not in visits
                and target in maps.places
                and (proposal.day, target) in alternatives
            ):
                by_origin.setdefault(original, (proposal.day, target, proposal.reason, False))
        for (original, _), replacement in sorted(closed.items()):
            if original in ordinary and original not in visits and replacement in maps.places:
                day = next(day for day, target in sorted(alternatives) if target == replacement)
                by_origin[original] = (day, replacement, "已核实原景点在可安排日期关闭。", True)
        return [
            {
                "type": "required_visit",
                "day": day,
                "original_place_id": original,
                "replacement_place_id": replacement,
                "message": f"原必去景点「{ordinary[original]}」本次替换为「{maps.places[replacement]['name']}」。",
                "reason": reason,
                "confirmed_closure": closed,
            }
            for original, (day, replacement, reason, closed) in by_origin.items()
        ]

    def draft_issues(draft, proposals=()):
        closed = confirmed_closed_replacements(req, data, draft)
        return check_draft_identity(
            req,
            draft,
            known_places(),
            data["hotels"],
            closed_replacements={original for original, _ in closed}
            | {row["original_place_id"] for row in required_visit_rows(draft, proposals)},
        )

    async def check_semantics(state, issues, visit_exceptions=(), *, check_purpose=False):
        if checker is None:
            return []
        draft = state["candidate"]
        routes = draft_route_rows(req, data, draft, maps)
        cases = []

        def add(kind, day, evidence):
            case_id = fingerprint([kind, day, evidence])
            if case_id not in checked_semantics:
                cases.append(
                    {"id": case_id, "kind": kind, "context": {"day": day, "evidence": evidence}}
                )
                checked_semantics.add(case_id)

        requirements = req.model_dump(
            mode="json",
            include={"notes", "must_visit", "selected_attractions", "visit_constraints"},
        )
        if (decision := state.get("user_decision_request")) and decision.matches(issues):
            issue = next(i for i in issues if issue_reference(i) == decision.issue_id)
            add(
                "user_pause",
                decision.day,
                {
                    "issue": issue,
                    "proposed_question": decision.model_dump(mode="json"),
                    "requirements": requirements,
                    "routes": [row for row in routes if row["day"] == decision.day],
                },
            )
        for exception in visit_exceptions:
            if exception["confirmed_closure"]:
                continue
            day = exception["day"]
            place_ids = {exception["original_place_id"], exception["replacement_place_id"]}
            add(
                "must_visit_replacement",
                day,
                {
                    "proposed_replacement": exception,
                    "requirements": requirements,
                    "routes": [row for row in routes if row["day"] == day],
                    "facts": model_context(
                        [f for f in data.get("planning_facts", []) if f["place_id"] in place_ids]
                    ),
                },
            )
        if check_purpose:
            for stop in draft.stops:
                place = maps.places.get(stop.place_id, {})
                if stop.kind == "activity" and (
                    stop.place_id == data["origin"]["id"]
                    or str(place.get("type", "")).startswith("交通设施")
                ):
                    add(
                        "ambiguous_place_purpose",
                        stop.day,
                        {
                            "stop": stop.model_dump(mode="json"),
                            "place": packet_context(place),
                            "requirements": requirements,
                        },
                    )
        if not cases:
            return []
        reports = await checker.check(cases)
        if reports is None:
            return []
        by_id = {case["id"]: case for case in cases}
        findings = []
        for report in reports:
            case = by_id[report.case_id]
            row = {
                **report.model_dump(mode="json"),
                "kind": case["kind"],
                "day": case["context"]["day"],
            }
            semantic_checks.append(row)
            if report.assessment == "unsupported" or (
                report.assessment == "uncertain" and report.suggestion
            ):
                findings.append(row)
        return findings

    def researchable_needs(needs, previous_requests):
        deferred = deferred_openings(
            data, [*previous_requests, {"needs": [need.model_dump() for need in needs]}]
        )
        deferred_facts = {tuple(key) for key in data.get("deferred_visit_facts", [])}
        result = []
        for need in needs:
            fields = [
                field
                for field in need.fields
                if field != "ticket_availability"
                and (need.place_id, need.day, field) not in deferred_facts
                and not (field == "opening_hours" and (need.place_id, need.day) in deferred)
            ]
            if fields == need.fields:
                result.append(need)
            elif fields:
                result.append(
                    need.model_copy(
                        update={
                            "fields": fields,
                            "defer_opening_to_user": False,
                            "question": "请核对本次日期的"
                            + "、".join(FIELD_NAMES[field] for field in fields),
                        }
                    )
                )
        return result

    def required_routes(draft):
        routes, days = [], set()
        pending = {tuple(pair) for pair in data.get("pending_route_checks", [])}
        for day, _, origin, _, stop in planned_legs(req, draft, data["origin"]["id"]):
            if (
                origin in maps.places
                and stop.place_id in maps.places
                and origin != stop.place_id
                and (origin, stop.place_id) not in pending
                and cached_route(maps.cache, origin, stop.place_id, req.transport) is None
            ):
                routes.append(
                    {
                        "kind": "route",
                        "origin_id": origin,
                        "destination_id": stop.place_id,
                        "transport": req.transport,
                        "reason": f"核实第{day}天到下一站的交通",
                    }
                )
                days.add(day)
        return routes, sorted(days)

    def unavailable_route_pairs(results):
        return {
            (item["query"]["origin_id"], item["query"]["destination_id"])
            for item in results
            if item.get("code") == "route_unavailable"
            and item["query"].get("transport") == req.transport
        }

    async def compare_automatic_hotels(draft, phase, result):
        if not (req.pace == "relaxed" or req.max_transport_minutes is not None):
            return
        if any(row["duration_minutes"] is None for row in draft_route_rows(req, data, draft, maps)):
            return
        # Mixed route lookup may consume a walking and a transit call.
        route_call_bound = 2 if req.transport == "mixed" else 1
        shortlist = hotel_shortlist(
            req,
            draft,
            data["hotels"],
            known_places(),
            maps.cache,
            max_queries=MAX_BATCH_QUERIES
            if maps.max_calls is None
            else min(MAX_BATCH_QUERIES, max(0, maps.max_calls - maps.calls) // route_call_bound),
            min_leg_minutes=30,
        )
        if shortlist is None:
            return
        anchors, hotel_ids, queries = shortlist
        if anchors in compared_hotel_anchors:
            return
        compared_hotel_anchors.add(anchors)
        if queries:
            coverage = await executor.execute(queries, phase=phase, model_round=usage.requests)
            result["results"].extend(
                {**item, "requested_by": "hotel_shortlist"} for item in coverage["results"]
            )
            result["new_information"] |= coverage["new_information"]
        trace.append(
            {
                "event": "hotel_shortlist",
                "model_round": usage.requests,
                "hotel_ids": list(hotel_ids),
                "query_count": len(queries),
                "detail": f"按相同晚间及次晨地点对照{len(hotel_ids)}家备选住宿，补查{len(queries)}条路线。",
            }
        )

    async def collect_adjacent_routes(draft, phase):
        routes, _ = required_routes(draft)
        queries = list({query_key(q): q for q in routes}.values())
        results = []
        for offset in range(0, len(queries), MAX_BATCH_QUERIES):
            batch = await executor.execute(
                queries[offset : offset + MAX_BATCH_QUERIES],
                phase=phase,
                model_round=usage.requests,
            )
            results.extend(batch["results"])
            record({"query_log": results.copy(), "evidence_results": results.copy()})
        return results

    async def collect_edit_evidence(state: PlanningState) -> dict:
        record({"planning_protocol": "evidence_first"})
        draft = state["candidate"]
        if (previous_plan.get("requirements") or {}).get("transport") == req.transport:
            modes = {"步行"} if req.transport == "walking" else {"步行", "公共交通"}
            pairs = {
                (origin, stop.place_id)
                for _, _, origin, _, stop in planned_legs(req, draft, data["origin"]["id"])
                if origin != stop.place_id
                and origin in maps.places
                and stop.place_id in maps.places
            }
            for row in previous_plan.get("route_table") or []:
                pair = row.get("origin_id"), row.get("destination_id")
                duration = row.get("duration_minutes")
                if (
                    pair in pairs
                    and row.get("status") == "map_estimate"
                    and type(duration) is int
                    and duration >= 0
                    and row.get("mode") in modes
                ):
                    maps.cache.setdefault((*pair, req.transport), row)
        results = await collect_adjacent_routes(draft, "user_edit_evidence")
        data["pending_route_checks"] = sorted(unavailable_route_pairs(results))
        return record(
            {
                "query_log": results,
                "evidence_results": [item for item in results if item["status"] != "ok"],
                "planning_protocol": "evidence_first",
            }
        )

    async def measure_skeleton_tradeoff(skeleton, phase):
        if any(getattr(q, "purpose", None) == "route_comparison" for q in skeleton.query_requests):
            trace.append({"event": "route_tradeoff", "status": "model_requested"})
            return {}, []
        fixed = {p["id"] for p in data.get("constrained_places", {}).values()}
        if booking := data.get("booking"):
            fixed.add(booking["id"])
        # A stop named in free text may also represent a commitment.
        places = known_places()
        fixed.update(p["id"] for p in places.values() if p.get("name") and p["name"] in req.notes)
        budget = 3
        if maps.max_calls is not None:
            calls_per_leg = 2 if req.transport == "mixed" else 1
            budget = min(budget, max(0, maps.max_calls - maps.calls) // calls_per_leg)
        choice = shortlist_tradeoff(
            req,
            skeleton,
            data["origin"]["id"],
            places,
            maps.cache,
            required={p["id"] for p in data["must_visit"]},
            fixed=fixed,
            query_budget=budget,
        )
        if choice is None:
            trace.append({"event": "route_tradeoff", "status": "no_eligible_candidate"})
            return {}, []
        packet, missing = choice
        queries = [
            {
                "kind": "route",
                "origin_id": start,
                "destination_id": end,
                "transport": req.transport,
                "purpose": "route_comparison",
                "reason": f"比较第{packet['day']}天同一起终点的两种走法",
            }
            for start, end in missing
        ]
        coverage = await executor.execute(queries, phase=phase, model_round=usage.requests)
        alternative = path_minutes(packet["alternative_path"], maps.cache, req.transport)
        packet["alternative_minutes"] = alternative
        trace.append(
            {
                "event": "route_tradeoff",
                **packet,
                "query_count": len(queries),
                "status": "measured" if alternative is not None else "unavailable",
            }
        )
        log = [{**row, "requested_by": "route_tradeoff"} for row in coverage["results"]]
        return packet if alternative is not None else {}, log

    async def collect_skeleton_evidence(state: PlanningState) -> dict:
        skeleton = state["skeleton"]
        phase = "skeleton_evidence"
        results = await collect_adjacent_routes(skeleton, phase)
        additional = await executor.execute(
            skeleton.query_requests, phase=phase, model_round=usage.requests
        )
        results.extend(additional["results"])
        await compare_automatic_hotels(
            skeleton, phase, {"results": results, "new_information": False}
        )
        data["pending_route_checks"] = sorted(unavailable_route_pairs(results))
        tradeoff, comparison_results = await measure_skeleton_tradeoff(skeleton, phase)
        raw_request = None
        research_needs = []
        if skeleton.information_needs:
            raw_request = PlanningInformationRequest(
                needs=skeleton.information_needs, reason="定时前核实骨架的营业和预约条件"
            )
            research_needs = researchable_needs(raw_request.needs, [])
        return record(
            {
                "route_tradeoff": tradeoff,
                "query_log": results + comparison_results,
                "evidence_results": results,
                "research_requests": [raw_request.model_dump(mode="json")] if raw_request else [],
                "information_request": PlanningInformationRequest(
                    needs=research_needs, reason=raw_request.reason
                )
                if research_needs
                else None,
            }
        )

    async def collect_queries(state):
        nonlocal check_decision_turn_used
        revision = (previous_plan or {}).get("revision_request", "")
        executor.allow_query_names(
            [
                q.query
                for q in state.get("query_requests", [])
                if getattr(q, "kind", None) == "place_search" and q.query in revision
            ]
        )
        draft = state["candidate"]
        light_issues = draft_issues(draft, state.get("required_visit_exception_proposals", []))
        legacy_initial_missing = (
            required_routes(draft)[0]
            if not settings.evidence_first
            and state["planning_phase"] == "first_draft"
            and not light_issues
            else []
        )
        auto_queries = []
        comparison_before = hotel_comparisons(req, draft, data["hotels"], maps.cache)
        if light_issues:
            diagnostics = [
                {
                    key: issue[key]
                    for key in ("code", "day", "stop_number", "place_id")
                    if key in issue
                }
                for issue in light_issues
            ]
            trace.append(
                {
                    "event": "draft_light_check",
                    "phase": state["planning_phase"],
                    "model_round": usage.requests,
                    "issues": diagnostics,
                    "detail": "草稿轻量检查待修订（"
                    + "、".join(
                        f"第{issue['day']}天 {issue['code']}" if "day" in issue else issue["code"]
                        for issue in diagnostics
                    )
                    + "）",
                }
            )
            result = {
                "results": [
                    {
                        "query": q.model_dump(mode="json"),
                        "status": "not_executed",
                        "code": "draft_light_check_failed",
                        "error": "草稿存在结构或身份问题，先修订草稿后再查询。",
                        "data": None,
                        "cache_hit": False,
                        "phase": state["planning_phase"],
                        "model_round": usage.requests,
                    }
                    for q in state.get("query_requests", [])
                ],
                "new_information": False,
            }
        else:
            result = await executor.execute(
                state.get("query_requests", []),
                phase=state["planning_phase"],
                model_round=usage.requests,
            )
            if settings.evidence_first:
                attempted = {query_key(item["query"]) for item in result["results"]}
                missing_routes, _ = required_routes(draft)
                auto_queries = list(
                    {
                        query_key(query): query
                        for query in missing_routes
                        if query_key(query) not in attempted
                    }.values()
                )
            for offset in range(0, len(auto_queries), MAX_BATCH_QUERIES):
                batch = await executor.execute(
                    auto_queries[offset : offset + MAX_BATCH_QUERIES],
                    phase=state["planning_phase"],
                    model_round=usage.requests,
                )
                result["results"].extend(
                    {**item, "requested_by": "draft_route"} for item in batch["results"]
                )
                result["new_information"] |= batch["new_information"]
            if not state.get("information_request"):
                await compare_automatic_hotels(draft, state["planning_phase"], result)
        results = result["results"]
        log = state.get("query_log", []) + results
        if (
            not previous_plan
            and continuation is None
            and not light_issues
            and not state["issues"]
            and state["review"]["status"] == "pending"
        ):
            draft, corrections = reconcile_estimated_arrivals(
                req, draft, data["origin"]["id"], maps.cache, state.get("assumptions", [])
            )
            if corrections:
                trace.append(
                    {
                        "event": "transfer_arrivals_corrected",
                        "phase": state["planning_phase"],
                        "legs": corrections,
                        "detail": f"已按地图用时校正{len(corrections)}段抵达时刻，休息和活动照原时刻执行。",
                    }
                )
                state = {**state, "candidate": draft}
        pending = {tuple(pair) for pair in data.get("pending_route_checks", [])}
        if not light_issues:
            pending.update(unavailable_route_pairs(results))
            data["pending_route_checks"] = sorted(pending)
        missing, missing_days = ([], []) if light_issues else required_routes(draft)
        issues = state["issues"] + [i for i in light_issues if i not in state["issues"]]
        comparison_after = hotel_comparisons(req, draft, data["hotels"], maps.cache)
        decision_days = {
            leg["day"]
            for key, legs in comparison_after.items()
            if not light_issues
            and comparison_before.get(key) != legs
            and any(leg["delta_minutes"] < 0 for leg in legs)
            for leg in legs
        }
        remaining_route_keys = {query_key(query) for query in missing}
        trip_wide_decision = any(
            query_key(query) not in remaining_route_keys for query in legacy_initial_missing
        )
        route_answer = False
        for item in results if not light_issues else []:
            query = item["query"]
            kind = query["kind"]
            if (
                state.get("waiting_for_route_evidence")
                and kind == "route"
                and (edit_base is not None or query.get("purpose") == "route_comparison")
                and item.get("new_information")
                and not item.get("requested_by")
            ):
                route_answer = True
            if settings.evidence_first and item.get("code") == "place_unresolved":
                key = query_key(query)
                if key in reported_unresolved_places:
                    pending_places = data.setdefault("pending_place_checks", [])
                    if query["query"] not in pending_places:
                        pending_places.append(query["query"])
                    continue
                reported_unresolved_places.add(key)
            required_meal = (
                kind == "nearby_restaurants" and query.get("purpose") == "required_for_plan"
            )
            meal_days = set()
            if required_meal:
                if meal_day := query.get("meal_day"):
                    if 1 <= meal_day <= req.days:
                        meal_days.add(meal_day)
                else:
                    meal_days = {
                        stop.day
                        for stop in draft.stops
                        if stop.kind == "meal" and stop.place_id == query["place_id"]
                    }
                # Unbound legacy requests still surface candidates. They do not
                # justify revising the whole itinerary when no meal matches.
                if not meal_days:
                    continue
            if item["status"] == "ok":
                if kind == "place_search" and item["new_information"]:
                    trip_wide_decision = True
                if required_meal and item["data"]:
                    key = (query_key(query), tuple(sorted(meal_days)), query.get("meal_period"))
                    if key not in delivered_meal_decisions:
                        delivered_meal_decisions.add(key)
                        decision_days.update(meal_days)
                if not required_meal or item["data"]:
                    continue
            elif item.get("requested_by") == "hotel_shortlist":
                # These routes compare optional alternatives; the actual draft
                # still needs verified routes and the full hard-constraint check.
                continue
            elif not (
                required_meal
                or kind == "place_search"
                or (item["status"] == "not_executed" and item.get("code") != "map_budget_exhausted")
            ):
                # Missing routes needed by the draft are reported below. A failed
                # optional comparison or dining suggestion can be read in the log.
                continue
            issues.append(
                {
                    "category": "draft_error",
                    "code": "query_failed",
                    "message": item["error"]
                    or "当前用餐要求所依赖的查询没有返回候选，请调整安排。",
                    "query": query,
                    **({"related_days": sorted(meal_days)} if meal_days else {}),
                }
            )
        if missing:
            issues.append(
                {
                    "category": "draft_error",
                    "code": "route_queries_missing",
                    "message": (
                        "这些路段补查后仍无法核实，请调整衔接或考虑已知可达的站点。"
                        if settings.evidence_first
                        else "草稿仍有未核实路段，请用起点和终点提交查询清单。"
                    ),
                    "required_queries": missing,
                    "related_days": missing_days,
                }
            )
        if not light_issues and (
            assist
            or auto_queries
            or trip_wide_decision
            or decision_days
            or state.get("information_request")
            or missing
            or pending
        ):
            # Diagnose the current draft while evidence is in flight. The final
            # validation still checks every leg after the planner edits the draft.
            day_start = minutes(req.start_time) if "start_time" in req.strict_preferences else 0
            for day, number, origin, previous_stop, stop in planned_legs(
                req, draft, data["origin"]["id"]
            ):
                route = cached_route(maps.cache, origin, stop.place_id, req.transport)
                if route is None and origin != stop.place_id:
                    if (origin, stop.place_id) in pending:
                        issues.append(
                            unavailable_route_issue(
                                day, number, maps.places[origin], maps.places[stop.place_id]
                            )
                        )
                    continue
                leg_issues = leg_timing_issues(
                    day,
                    number,
                    stop,
                    maps.places[origin],
                    maps.places[stop.place_id],
                    minutes(previous_stop.end_time) if previous_stop else day_start,
                    route["duration_minutes"] if route else 0,
                )
                issues.extend(issue for issue in leg_issues if issue not in issues)
        request = state.get("information_request")
        research_keys = {
            (need.place_id, need.day, field, need.source_url or "")
            for need in (request.needs if request and not light_issues else [])
            for field in need.fields
        }
        fingerprint = json.dumps(
            {
                "draft": draft_identity(state["candidate"]),
                "queries": sorted({query_key(r["query"]) for r in results}, key=repr),
                "research_keys": sorted(research_keys),
                "facts": state.get("research_facts", []),
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        count = repeated.get(fingerprint, 0)
        repeated[fingerprint] = count + 1
        update = {
            "candidate": draft,
            "evidence_results": results,
            "query_log": log,
            "issues": issues,
            "facts_updated": trip_wide_decision or bool(decision_days) or route_answer,
            "evidence_revision_days": None if trip_wide_decision else sorted(decision_days),
            "outcome": None,
            "light_check_failed": bool(light_issues),
        }
        if not result["new_information"] and issues and count >= 2:
            update.update(
                outcome="incomplete", error="草稿和重复查询持续没有新进展，已保留草稿与具体问题。"
            )
        if (
            not request
            and not update["facts_updated"]
            and (decision := state.get("user_decision_request"))
            and decision.matches(issues)
        ):
            findings = await check_semantics(state, issues)
            if findings and not check_decision_turn_used:
                check_decision_turn_used = True
                update.update(check_findings=findings, outcome=None, error=None)
            else:
                update.update(
                    outcome="needs_user_decision",
                    user_decision=decision.model_dump(mode="json"),
                    error=None,
                )
        elif (
            not request
            and not light_issues
            and not update["outcome"]
            and (issues or trip_wide_decision or decision_days)
        ):
            update["check_findings"] = await check_semantics(state, [], check_purpose=True)
        record(update)
        await save_draft({**state, **update}, "evidence")
        return update

    async def research_information(state: PlanningState) -> dict:
        request = state["information_request"]
        if researcher is None:
            return record(
                {
                    "outcome": "needs_information",
                    "issues": state["issues"] + information_issues(request),
                }
            )
        if settings.max_requests is not None and usage.requests >= settings.max_requests:
            return record(
                {
                    "outcome": "incomplete",
                    "issues": state["issues"] + information_issues(request),
                    "error": "共享模型请求预算已用完，未启动额外研究；不代表需求无解。",
                }
            )
        critical = {(n["place_id"], n["day"]): n for n in data.get("critical_needs", [])}
        requested_keys = []
        eligible = []
        for need in request.needs:
            item = need.model_dump(mode="json")
            key = (need.place_id, need.day)
            requested_keys.extend((*key, field) for field in need.fields)
            wanted = (*key, need.source_url)
            reuse = (
                need.source_url
                and wanted not in reused_sources
                and any(
                    (item["place_id"], item["day"], item["url"]) == wanted
                    for item in research_sources()
                )
            )
            fields = [
                field
                for field in need.fields
                if not limit_for((*key, field))
                or (reuse and limit_for((*key, field)) == "search_limit_reached")
            ]
            if fields:
                updates = {"fields": fields, "source_url": need.source_url if reuse else None}
                if reuse:
                    reused_sources.add(wanted)
                if fields != need.fields:
                    updates["question"] = "确认" + "、".join(FIELD_NAMES[field] for field in fields)
                eligible.append(need.model_copy(update=updates))
            item["fields"] = list(
                dict.fromkeys(critical.get(key, {}).get("fields", []) + need.fields)
            )
            critical[key] = item
        data["critical_needs"] = list(critical.values())
        rounds = state["research_rounds"]
        report = {"outcome": "complete"}
        if eligible:
            data["research_history"] = state["research_facts"]
            data["research_feedback"] = state.get("research_diagnostics", [])
            required_ids = {place["id"] for place in data.get("must_visit", [])}
            if booking := data.get("booking"):
                required_ids.add(booking["id"])
            eligible.sort(key=lambda need: need.place_id not in required_ids)
            rounds += 1
            record({"research_rounds": rounds})
            report = await researcher(eligible, research_attempts)
        old_facts = {fact_key(f): f for f in state["research_facts"]}
        facts = state["research_facts"] + report.get("facts", [])
        # Keep history for audit/context; business checks use the latest version
        # of each field so superseded opening windows cannot contradict repairs.
        latest = {(f["place_id"], f["day"], f["field"]): f for f in facts}
        data["planning_facts"] = list(latest.values())
        outcome = report.get("outcome", "needs_information")
        changed = {
            key
            for key in requested_keys
            if key in latest
            and usable_research_fact(latest[key])
            and latest[key] != old_facts.get(key)
        }
        new_unknown = {
            key
            for key in requested_keys
            if key in latest
            and not usable_research_fact(latest[key])
            and (key not in old_facts or usable_research_fact(old_facts[key]))
        }
        unconfirmed = {tuple(pair) for pair in data.get("unconfirmed_openings", [])}
        new_pending = {
            (place, day)
            for place, day, field in requested_keys
            if field == "opening_hours"
            and (place, day, field) in latest
            and not usable_research_fact(latest[(place, day, field)])
        } - unconfirmed
        data["unconfirmed_openings"] = sorted(unconfirmed | new_pending)
        limit_feedback = []
        for key in dict.fromkeys(requested_keys):
            code = limit_for(key)
            if not code:
                continue
            place_id, day, field = key
            place_name = known_places()[place_id]["name"]
            label = FIELD_NAMES[field]
            attempts = research_attempts.get(key, 0)
            fact_available = key in latest and usable_research_fact(latest[key])
            detail = {
                "search_limit_reached": f"已查过{attempts}次，本轮不会继续查。",
                "live_availability_unverified": "当前没有实时库存接口，请到官方渠道确认；已跳过网页检索。",
                "user_fact_supplied": "用户已补充资料，请直接使用，不再执行搜索。",
            }[code]
            limit_feedback.append(
                {
                    "place_id": place_id,
                    "day": day,
                    "field": field,
                    "date": (req.date + timedelta(days=day - 1)).isoformat(),
                    "code": code,
                    "search_attempts": attempts,
                    "fact_available": fact_available,
                    "message": f"第{day}天 {place_name}的{label}：{detail}",
                }
            )
        newly_limited = [
            item
            for item in limit_feedback
            if (item["place_id"], item["day"], item["field"]) not in informed_limits
        ]
        for item in newly_limited:
            informed_limits[(item["place_id"], item["day"], item["field"])] = item
            trace.append({"event": "research_field_limited", **item})
        issues = [
            issue
            for issue in report.get("issues", [])
            if set(issue.get("missing_fields", ())) != {"opening_hours"}
        ]
        failed_contract = any(
            d.get("code") == "model_output_invalid" for d in report.get("diagnostics", [])
        )
        can_return = outcome in {"complete", "needs_information"} or failed_contract
        if can_return:
            pending = {
                key
                for key in requested_keys
                if key not in latest or not usable_research_fact(latest[key])
            }
            previous_pending = {tuple(key) for key in data.get("deferred_visit_facts", [])}
            data["deferred_visit_facts"] = sorted(previous_pending | pending)
            new_unknown.update(pending - previous_pending)
            issues = [issue for issue in issues if issue.get("category") != "missing_fact"]
            if failed_contract:
                report["error"] = None
        if not eligible and not newly_limited:
            issues = [
                {
                    **item,
                    "category": "missing_fact",
                    "code": "research_no_progress",
                    "missing_fields": [item["field"]],
                }
                for item in limit_feedback
                if not item["fact_available"]
            ]
            can_return = False
            if issues:
                outcome = "needs_information"
                detail = "规划仍在请求已拦截的资料，已停止本轮补查并保留草稿与历次证据。"
                report["error"] = detail
            else:
                outcome = None
                detail = "重复请求的资料已经具备，使用当前草稿继续校验。"
            trace.append({"event": "research_no_progress", "detail": detail})
        elif newly_limited and not eligible:
            issues = [
                {**item, "category": "missing_fact", "missing_fields": [item["field"]]}
                for item in newly_limited
                if not item["fact_available"]
            ]
        if (
            can_return
            and settings.max_requests is not None
            and usage.requests >= settings.max_requests
        ):
            outcome = "incomplete"
            can_return = False
            report["error"] = "资料处理后模型轮次已耗尽，已保留草稿、事实与缺口。"
        update = record(
            {
                "research_rounds": rounds,
                "research_search_calls": state["research_search_calls"]
                + report.get("search_calls", 0),
                "research_facts": facts,
                "research_diagnostics": state.get("research_diagnostics", [])
                + report.get("diagnostics", []),
                "research_limits": list(informed_limits.values()),
                "facts_updated": bool(changed),
                "evidence_revision_days": sorted(
                    {day for _, day, _ in changed | new_unknown}
                    | {item["day"] for item in newly_limited}
                ),
                "information_request": None,
                "outcome": None if can_return else outcome,
                "issues": state["issues"] + issues,
                "error": report.get("error"),
            }
        )
        await save_draft({**state, **update}, state["planning_phase"])
        return update

    async def check_candidate(state: PlanningState) -> dict:
        nonlocal check_decision_turn_used
        signature = state["candidate"].model_dump_json()
        if (
            settings.max_candidates is not None
            and signature not in checked
            and len(checked) >= settings.max_candidates
        ):
            return record(
                {
                    "outcome": "incomplete",
                    "error": f"最多检查{settings.max_candidates}份候选，当前草稿已保存。",
                }
            )
        checked.add(signature)
        visit_proposals = state.get("required_visit_exception_proposals", [])
        visit_exceptions = required_visit_rows(state["candidate"], visit_proposals)
        identities = draft_issues(state["candidate"], visit_proposals)
        issues = identities or await validate(req, state["candidate"], data, maps)
        replaced_required = {row["original_place_id"] for row in visit_exceptions}
        issues = [
            issue
            for issue in issues
            if issue["code"] != "must_visit" or issue.get("place_id") not in replaced_required
        ]
        critical = unresolved_critical_facts(
            state["candidate"],
            data.get("critical_needs", []),
            data.get("planning_facts", []),
            deferred_openings={
                (check["place_id"], check["day"])
                for check in opening_checks(
                    req, data, state["candidate"], state.get("research_requests", [])
                )
            },
            deferred_facts={tuple(key) for key in data.get("deferred_visit_facts", [])},
        )
        critical.extend(
            {
                "category": "missing_fact",
                "code": "ticket_confirmation_required",
                "day": check["day"],
                "place_id": check["place_id"],
                "start_time": check["start_time"],
                "missing_fields": ["ticket_availability"],
                "message": f"请先确认第{check['day']}天 {check['start_time']} 拟定场次有票。",
            }
            for check in ticket_checks(req, state["candidate"], data, [], state["research_facts"])
            if check["required"] and not check["confirmed"]
        )
        for issue in critical:
            issue["diagnostics"] = [
                d
                for d in state.get("research_diagnostics", [])
                if d["place_id"] == issue["place_id"]
                and d["day"] == issue["day"]
                and d["field"] in issue["missing_fields"]
                and not d.get("resolved")
            ]
        issues.extend(critical)
        exceptions = pacing_exceptions(issues, state.get("pacing_exception_proposals", []))
        if (
            exceptions
            and len(exceptions) == len(issues)
            and all(
                row["duration_minutes"] is not None
                for row in draft_route_rows(req, data, state["candidate"], maps)
            )
        ):
            issues = []
            trace.append(
                {
                    "event": "constraint_exceptions",
                    "detail": "已知路线可行，另列需要用户接受的本次节奏上限例外",
                }
            )
        else:
            exceptions = []
        if not issues:
            exceptions.extend(visit_exceptions)
        decision = state.get("user_decision_request")
        wants_pause = not critical and decision is not None and decision.matches(issues)
        findings = []
        if wants_pause or not issues:
            findings = await check_semantics(
                state, issues, visit_exceptions if not issues else (), check_purpose=not issues
            )
        if findings and not check_decision_turn_used:
            check_decision_turn_used = True
            return record(
                {
                    "issues": issues,
                    "check_findings": findings,
                    "evidence_revision_days": sorted({item["day"] for item in findings}),
                    "constraint_exceptions": [],
                    "outcome": None,
                    "attempts": len(checked),
                }
            )
        outcome = None
        if not issues and assist:
            if assist.tasks:
                unused = await assist.take(
                    state["candidate"],
                    assist_context(state["candidate"], state),
                    executor,
                    decision_point="delivery",
                )
                for row in unused:
                    row["status"] = "unused"
            assist.finish(state["candidate"])
            outcome = "ready"
        trace.append(
            {
                "event": "validation",
                "detail": "；".join(i["message"] for i in issues)
                or "已知地点、预约与时间可行性检查通过；偏好偏离另行展示",
            }
        )
        if critical and len(issues) == len(critical):
            outcome = "needs_information"
        elif (
            issues
            and settings.max_candidates is not None
            and len(checked) >= settings.max_candidates
        ):
            outcome = "incomplete"
        if wants_pause:
            outcome = "needs_user_decision"
        return record(
            {
                "issues": issues,
                "constraint_exceptions": exceptions,
                "outcome": outcome,
                "attempts": len(checked),
                **(
                    {"user_decision": decision.model_dump(mode="json")}
                    if outcome == "needs_user_decision" and decision
                    else {}
                ),
            }
        )

    def review_context(state):
        routes = draft_route_rows(req, data, state["candidate"], maps)
        current_pairs = {(row["origin_id"], row["destination_id"]) for row in routes}
        meal_evidence = {}
        meal_stops = [stop for stop in state["candidate"].stops if stop.kind == "meal"]
        for entry in state.get("query_log", []):
            query = entry["query"]
            if query["kind"] != "nearby_restaurants" or entry["status"] != "ok":
                continue
            anchor = query["place_id"]
            day, period = query.get("meal_day"), query.get("meal_period")
            if not any(stop.day == day if day else stop.place_id == anchor for stop in meal_stops):
                continue
            meal_evidence[(anchor, day, period)] = {
                "place_id": anchor,
                **({"meal_day": day, "meal_period": period} if day else {}),
                "options": entry["data"],
            }
        return {
            "requirements": {**req.model_dump(mode="json"), "hotel_nights": req.hotel_nights},
            "revision_request": (previous_plan or {}).get("revision_request"),
            "queried_data": packet_context(model_context(data)),
            "known_places": packet_context(list(known_places().values())),
            "route_table": routes,
            "alternative_routes": [
                route
                for (origin_id, destination_id, _), route in maps.cache.items()
                if (origin_id, destination_id) not in current_pairs
            ],
            "meal_query_results": list(meal_evidence.values()),
            "draft": state["candidate"].model_dump(mode="json"),
            "program_issues": model_context(state["issues"]),
            "constraint_exceptions": state.get("constraint_exceptions", []),
            "preference_deviations": preference_deviations(req, state["candidate"], data, maps),
            "ticket_status": ticket_status(state["candidate"]),
            "opening_checks": opening_checks(
                req, data, state["candidate"], state.get("research_requests", [])
            ),
            "pending_visit_facts": pending_visit_facts(req, data, state["candidate"]),
            "closed_visit_replacements": [
                {"original_place_id": original, "day": day, "replacement_place_id": replacement}
                for (original, day), replacement in confirmed_closed_replacements(
                    req, data, state["candidate"]
                ).items()
            ],
            # Only the cited original positions reach final independent review.
            "review": {
                "status": state["review"]["status"],
                "initial": state["review"].get("initial"),
                "planner_decisions": state["review"].get("planner_response", {}).get("decisions"),
                **(
                    {"original_draft": state["review"]["original_draft"]}
                    if state["review"]["status"] == "awaiting_adjudication"
                    else {}
                ),
            },
        }

    def review_budget(stage):
        if settings.max_requests is None or usage.requests < settings.max_requests:
            return None
        return record(
            {
                "outcome": "incomplete",
                "error": "共享模型请求预算已用完，校验协商尚未完成；不代表规划分歧或需求无解。",
                "review": {
                    **progress.get("review", {}),
                    "status": "incomplete",
                    "pending_stage": stage,
                },
            }
        )

    async def review_candidate(state):
        if stopped := review_budget("initial_review"):
            return stopped
        trace.append(
            {"event": "review", "role": "reviewer", "detail": "独立校验Agent检查完整行程与用户体验"}
        )
        report = await review_session.review(review_context(state))
        validate_positions(report, state["candidate"])
        approved = not report.suggestions
        return record(
            {
                "outcome": "ready" if approved else None,
                "review": {
                    "version": 1,
                    "status": "approved" if approved else "awaiting_planner",
                    "initial": report.model_dump(mode="json"),
                    "original_draft": state["candidate"].model_dump(mode="json"),
                },
            }
        )

    async def respond_to_review(state):
        nonlocal replacement_baseline
        if stopped := review_budget("planner_response"):
            return stopped
        report = ReviewReport.model_validate(state["review"]["initial"])
        response = await review_session.respond(
            {
                **review_context(state),
                "revision_days": sorted({p.day for s in report.suggestions for p in s.positions}),
                "hotel_revision_days": sorted(hotel_revision_days(req)),
                "protected_days": state.get("protected_days", []),
            }
        )
        validate_response(response, report)
        original = state["candidate"]
        revised = None
        if response.patch is not None:
            adopted = {d.suggestion_id for d in response.decisions if d.action == "revise"}
            days = {
                p.day
                for s in report.suggestions
                if s.suggestion_id in adopted and s.note_issue is None
                for p in s.positions
            }
            try:
                extra = linked_revision_days(
                    req, original, response.patch, days, response.scope_reason
                )
                revised = apply_itinerary_patch(req, original, response.patch, days | extra)
                if extra:
                    trace.append(
                        {
                            "event": "revision_scope_expanded",
                            "days": sorted(days | extra),
                            "detail": response.scope_reason,
                        }
                    )
            except DraftPatchError as exc:
                raise ReviewContractError(str(exc)) from None
        if response.note_edits:
            revised = apply_review_note_edits(original, revised or original, response, report)
        identity_issues = []
        if revised is not None:
            revised = carry_closed_visit_replacements(revised, original)
            try:
                check_protected_days(revised, set(state.get("protected_days", [])))
            except DraftPatchError as exc:
                raise ReviewContractError(str(exc)) from None
            identity_issues = draft_issues(
                revised, state.get("required_visit_exception_proposals", [])
            )
            if not identity_issues:
                replacement_baseline = revised
        trace.append(
            {
                "event": "review_response",
                "role": "planner",
                "detail": "规划Agent逐项解释采纳或不修改的理由，重新运行程序检查",
            }
        )
        updated = {
            **state["review"],
            "status": "awaiting_adjudication",
            "planner_response": {
                **response.model_dump(mode="json", exclude={"patch"}),
                "revised_itinerary": revised.model_dump(mode="json")
                if revised is not None
                else None,
            },
        }
        if (
            revised is not None
            and settings.max_candidates is not None
            and state["attempts"] >= settings.max_candidates
        ):
            return record(
                {
                    "review": {
                        **updated,
                        "status": "incomplete",
                        "pending_stage": "candidate_limit",
                    },
                    "outcome": "incomplete",
                    "error": "已达到最多3份候选草稿，未继续采用额外修订；不代表双方分歧或需求无解。",
                }
            )
        update = {
            "review": updated,
            "candidate": revised or state["candidate"],
            "constraint_exceptions": [],
            "pacing_exception_proposals": [
                item
                for item in state.get("pacing_exception_proposals", [])
                if revised is None
                or [s for s in revised.stops if s.day == item.day]
                == [s for s in original.stops if s.day == item.day]
            ],
            "query_requests": response.query_requests,
            "information_request": None,
            "planning_phase": "review_revision",
            # Discard stale draft messages before any program-driven repair.
            "messages": [],
            "issues": identity_issues,
            "outcome": None,
        }
        record(update)
        await save_draft({**state, **update}, "review_revision")
        return update

    async def adjudicate_review(state):
        if stopped := review_budget("final_review"):
            return stopped
        report = await review_session.review(review_context(state))
        validate_positions(
            report, state["candidate"], Itinerary.model_validate(state["review"]["original_draft"])
        )
        approved = not report.suggestions
        trace.append(
            {
                "event": "review_adjudication",
                "role": "reviewer",
                "detail": "校验Agent认同最新方案及解释"
                if approved
                else "双方仍有规划分歧，保留草稿与双方理由，等待用户协调",
            }
        )
        return record(
            {
                "outcome": "ready" if approved else "needs_user_decision",
                "review": {
                    **state["review"],
                    "status": "approved" if approved else "disputed",
                    "final": report.model_dump(mode="json"),
                },
                "issues": []
                if approved
                else [
                    {
                        "category": "review_disagreement",
                        "code": "review_disagreement",
                        "message": s.concern,
                        "day": s.positions[0].day,
                        "stop_number": s.positions[0].stop_number,
                        "place_id": s.positions[0].place_id,
                        "suggestion_id": s.suggestion_id,
                    }
                    for s in report.suggestions
                ],
            }
        )

    def after_preflight(state):
        return END if state.get("outcome") else "prepare_evidence"

    def after_prepare(state):
        if state.get("outcome"):
            return END
        if edit_base is not None:
            return "collect_edit_evidence"
        return (
            "propose_skeleton"
            if settings.evidence_first
            and not continuation
            and (not edit_context or edit_context.get("itinerary"))
            else "propose"
        )

    def after_proposal(state):
        if state.get("outcome"):
            return END
        if state.get("scope_expansion_pending"):
            return "propose"
        return "collect_queries"

    def after_queries(state):
        if state.get("outcome"):
            return END
        if state.get("light_check_failed"):
            return "propose"
        if state.get("information_request"):
            return "research_information"
        return (
            "propose"
            if state["issues"]
            or state.get("facts_updated")
            or state.get("revision_evidence_followup")
            else "check_candidate"
        )

    def after_research(state):
        if state.get("outcome"):
            return END
        return (
            "propose"
            if not state.get("candidate")
            or state.get("evidence_revision_days")
            or state["issues"]
            or state.get("revision_evidence_followup")
            else "check_candidate"
        )

    def next_step(state):
        if state.get("outcome"):
            return END
        if state["issues"] or state.get("check_findings"):
            return "propose"
        return (
            "adjudicate_review"
            if state["review"]["status"] == "awaiting_adjudication"
            else "review_candidate"
        )

    graph = StateGraph(PlanningState)
    graph.add_node("preflight", preflight)
    graph.add_node("prepare_evidence", prepare_evidence)
    graph.add_node("propose_skeleton", propose_skeleton)
    graph.add_node("collect_edit_evidence", collect_edit_evidence)
    graph.add_node("collect_skeleton_evidence", collect_skeleton_evidence)
    graph.add_node("propose", propose)
    graph.add_node("collect_queries", collect_queries)
    graph.add_node("research_information", research_information)
    graph.add_node("check_candidate", check_candidate)
    graph.add_node("review_candidate", review_candidate)
    graph.add_node("respond_to_review", respond_to_review)
    graph.add_node("adjudicate_review", adjudicate_review)
    graph.add_edge(START, "preflight")
    graph.add_conditional_edges("preflight", after_preflight)
    graph.add_conditional_edges("prepare_evidence", after_prepare)
    graph.add_edge("collect_edit_evidence", "propose")
    graph.add_conditional_edges(
        "propose_skeleton",
        lambda state: END if state.get("outcome") else "collect_skeleton_evidence",
    )
    graph.add_conditional_edges(
        "collect_skeleton_evidence",
        lambda state: "research_information" if state.get("information_request") else "propose",
    )
    graph.add_conditional_edges("propose", after_proposal)
    graph.add_conditional_edges("collect_queries", after_queries)
    graph.add_conditional_edges("research_information", after_research)
    graph.add_conditional_edges("check_candidate", next_step)
    graph.add_conditional_edges(
        "review_candidate", lambda state: END if state.get("outcome") else "respond_to_review"
    )
    graph.add_conditional_edges(
        "respond_to_review", lambda state: END if state.get("outcome") else "collect_queries"
    )
    graph.add_edge("adjudicate_review", END)
    try:
        return await graph.compile().ainvoke({}, config={"recursion_limit": 1000})
    finally:
        if assist:
            await assist.close()


async def explain_itinerary(
    candidate: dict, question: str, settings: Settings, transport=None
) -> str | None:
    itinerary = candidate["itinerary"]
    used = {stop["place_id"] for stop in itinerary["stops"]}
    context = {
        "question": question,
        "itinerary": itinerary,
        "places": {
            place["id"]: place["name"]
            for place in candidate.get("places", [])
            if place["id"] in used
        },
        **{
            key: candidate.get(key)
            for key in ("requirements", "route_table", "daily_metrics", "constraint_exceptions")
        },
    }
    async with AsyncOpenAI(
        api_key=settings.api_key.get_secret_value(),
        base_url=settings.base_url,
        http_client=httpx2.AsyncClient(timeout=30, transport=transport, follow_redirects=False),
        max_retries=0,
    ) as client:
        response = await client.chat.completions.create(
            model=settings.model,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "依据所给行程回答用户问题。用户说交通多时，先说明哪天哪些路段耗时、"
                        "安排保留了哪些需求、实际取舍。只引用记录中的证据，区分地图时长、缓冲和未知路线。"
                        "用户明确要求修改时，说明可通过「基于此方案修改」发起；这里不重排、不改需求、"
                        "不查询外部资料、不编造未比较的候选。简洁中文回答。"
                    ),
                },
                {"role": "user", "content": json.dumps(model_context(context), ensure_ascii=False)},
            ],
            max_tokens=700,
            extra_body={"thinking": {"type": "disabled"}},
        )
    answer = (response.choices[0].message.content or "").strip() if response.choices else ""
    return answer or None


async def run_plan(
    req: Requirements,
    mode: str,
    settings: Settings,
    previous_plan=None,
    transport=None,
    research_context: dict | None = None,
    on_draft=None,
    continuation: PlanningContinuation | None = None,
) -> dict:
    if not map_configured(settings):
        raise MapError("请先配置AMAP_API_KEY（高德Web服务Key），才能使用真实地点与路线规划")
    if mode == "deepseek" and not settings.configured:
        raise MapError("请先在本地.env配置DEEPSEEK_API_KEY")
    trace, issues, result, error = [], [], None, None
    outcome, progress = "incomplete", {}
    model_usage = RunUsage()
    recorder = ModelUsageRecorder(settings.max_requests if settings.assisted_planning else None)
    data = {"hotel": None, "hotels": []}
    research_context = load_evidence(
        research_context,
        req.model_dump(mode="json"),
        research_context.get("requirements_revision") if isinstance(research_context, dict) else 0,
    )
    async with httpx2.AsyncClient(
        timeout=15, transport=transport, follow_redirects=False
    ) as client:
        maps = MapClient(
            client,
            settings.amap_api_key.get_secret_value(),
            max_calls=None,
            interval=0.4 if transport is None else 0,
        )
        try:
            async with asyncio.timeout(settings.run_timeout):
                if mode == "basic":
                    data = await prepare(req, maps, trace)
                    result = await schedule(req, data, maps)
                    trace.append(
                        {
                            "event": "schedule",
                            "detail": "按真实路段耗时、地理距离和预约时间进行约束排程",
                        }
                    )
                    issues = await validate(req, result, data, maps)
                    outcome = "incomplete" if issues else "ready"
                    trace.append(
                        {
                            "event": "validation",
                            "detail": "；".join(i["message"] for i in issues)
                            or "已知时间、预约、地点与预算预留检查通过",
                        }
                    )
                else:
                    async with AsyncOpenAI(
                        api_key=settings.api_key.get_secret_value(),
                        base_url=settings.base_url,
                        # The SDK owns and closes its client. Keep the map client
                        # alive for final validation after the SDK context exits.
                        http_client=httpx2.AsyncClient(
                            timeout=settings.run_timeout,
                            transport=transport,
                            follow_redirects=False,
                            event_hooks={
                                "request": [recorder.request],
                                "response": [recorder.response],
                            },
                        ),
                        max_retries=0,
                    ) as sdk:
                        provider = OpenAIProvider(openai_client=sdk)
                        profile = OpenAIModelProfile(
                            # DeepSeek documents max_tokens; the OpenAI
                            # default otherwise emits max_completion_tokens.
                            openai_chat_supports_max_completion_tokens=(
                                settings.base_url.rstrip("/")
                                not in (
                                    "https://api.deepseek.com",
                                    "https://api.deepseek.com/v1",
                                )
                            ),
                            openai_supports_strict_tool_definition=False,
                            supports_forced_tool_choice=False,
                            openai_chat_thinking_field="reasoning_content",
                            openai_chat_send_back_thinking_parts="field",
                            openai_chat_thinking_requires_field_on_tool_calls=True,
                            openai_chat_supports_max_reasoning_effort=True,
                        )
                        model = OpenAIChatModel(settings.model, provider=provider, profile=profile)
                        planner_model = OpenAIChatModel(
                            settings.model_for("planner"), provider=provider, profile=profile
                        )
                        assist_models = (
                            {
                                role: OpenAIChatModel(
                                    settings.model_for(role), provider=provider, profile=profile
                                )
                                for role in ("experience", "constraint", "checker")
                            }
                            if settings.assisted_planning
                            else None
                        )
                        agent = Agent(
                            planner_model,
                            output_type=ToolOutput(
                                DraftProposal, name="draft_proposal", strict=False
                            ),
                            retries=1,
                            instructions=None,
                        )

                        async def research(needs, search_attempts):
                            archived = progress.get("research_sources", [])
                            with recorder.role("research"), recorder.stage("research"):
                                return await research_missing_information(
                                    model,
                                    needs,
                                    req,
                                    maps.places,
                                    settings,
                                    model_usage,
                                    trace,
                                    transport=transport,
                                    prefetch=True,
                                    prior_facts=data.get("research_history", []),
                                    prior_diagnostics=data.get("research_feedback", []),
                                    search_attempts=search_attempts,
                                    archive=archived,
                                    on_sources=lambda sources: progress.update(
                                        {"research_sources": archived + sources}
                                    ),
                                    on_progress=lambda facts, diagnostics: progress.update(
                                        {
                                            "research_facts": data.get("research_history", [])
                                            + facts,
                                            "research_diagnostics": data.get(
                                                "research_feedback", []
                                            )
                                            + diagnostics,
                                        }
                                    ),
                                )

                        state = await run_planning_graph(
                            agent,
                            req,
                            maps,
                            data,
                            trace,
                            previous_plan,
                            settings,
                            model_usage,
                            research_context,
                            researcher=research,
                            review_session=ReviewSession(
                                model, agent, settings, model_usage, recorder
                            ),
                            progress=progress,
                            on_draft=on_draft,
                            recorder=recorder,
                            continuation=continuation,
                            assist_models=assist_models,
                        )
                        issues = state.get("issues", [])
                        error = state.get("error")
                        outcome = state.get("outcome") or "incomplete"
                        if outcome == "ready" and not issues and not error:
                            result = state.get("candidate")
        except (
            MapError,
            TimeoutError,
            ModelHTTPError,
            ModelConnectionError,
            UnexpectedModelBehavior,
            UsageLimitExceeded,
        ) as exc:
            outcome = (
                "incomplete"
                if isinstance(exc, (TimeoutError, UsageLimitExceeded, UnexpectedModelBehavior))
                else "service_error"
            )
            issues = progress.get("issues", issues)
            if progress.get("information_request"):
                issues = issues + information_issues(progress["information_request"])
            error = (
                str(exc)
                if isinstance(exc, (MapError, ReviewContractError))
                else f"本次规划未完成（{type(exc).__name__}），请检查接口配置或减少活动后重试；没有改用固定数据。"
            )
        measured = result or progress.get("candidate")
        metrics = []
        itinerary_routes, route_rows = [], []
        if measured and data.get("origin"):
            route_rows = draft_route_rows(req, data, measured, maps)
            travel = dict.fromkeys(range(1, req.days + 1), 0)
            for row in route_rows:
                day = row["day"]
                duration = row["duration_minutes"]
                travel[day] = (
                    None if duration is None or travel[day] is None else travel[day] + duration
                )
                if result:
                    leg = cached_route(
                        maps.cache, row["origin_id"], row["destination_id"], req.transport
                    )
                    if leg:
                        itinerary_routes.append(
                            {**leg, "day": day, "stop_index": row["stop_number"] - 1}
                        )
            metrics = daily_metrics(req, measured, data.get("experience_groups", []), travel)
        hotel = next((h for h in data["hotels"] if result and h["id"] == result.hotel_id), None)
        observation = recorder.snapshot(settings)
        search_audits = [
            event.get("billable") for event in trace if event["event"] == "research_search"
        ]
        search_attempts = sum(event["event"] == "research_search_attempt" for event in trace)
        fetch_results = [event for event in trace if event["event"] == "research_fetch"]
        fetch_audits = [
            event.get("billable")
            for event in fetch_results
            if event.get("code") != "fetch_url_invalid"
        ]
        # A locally rejected URL never reached the provider. An interrupted
        # request may still have been processed and has an unknown fee.
        fetch_attempts = sum(event["event"] == "research_fetch_attempt" for event in trace) - sum(
            event.get("code") == "fetch_url_invalid" for event in fetch_results
        )
        api_cost = estimate_cost(
            observation["model_calls"],
            search_audits + [None] * max(0, search_attempts - len(search_audits)),
            fetch_billable=fetch_audits + [None] * max(0, fetch_attempts - len(fetch_audits)),
            official=settings.base_url.rstrip("/")
            in ("https://api.deepseek.com", "https://api.deepseek.com/v1"),
        )
        return {
            "status": "ready" if result and not issues and not error else "conflict",
            "outcome": outcome,
            "constraint_exceptions": progress.get("constraint_exceptions", []) if result else [],
            "semantic_checks": progress.get("semantic_checks", []),
            "user_decision": progress.get("user_decision")
            if outcome == "needs_user_decision"
            else None,
            "itinerary": result.model_dump(mode="json") if result else None,
            "draft": progress["candidate"].model_dump(mode="json")
            if result is None and progress.get("candidate")
            else None,
            "research_facts": progress.get("research_facts", []),
            "research_sources": progress.get("research_sources", []),
            "planning_protocol": progress.get("planning_protocol", "draft_first"),
            "query_log": progress.get("query_log", []),
            **(
                {
                    "user_supplied_facts": continuation.new_facts,
                    "carried_query_results": list(continuation.query_results.values()),
                    "carried_research_attempts": [
                        {
                            "place_id": key[0],
                            "day": key[1],
                            "field": key[2],
                            "search_attempts": attempts,
                        }
                        for key, attempts in continuation.search_attempts.items()
                    ],
                }
                if continuation
                else {}
            ),
            "assumptions": progress.get("assumptions", []),
            "research_diagnostics": progress.get("research_diagnostics", []),
            "research_requests": progress.get("research_requests", []),
            "research_limits": progress.get("research_limits", []),
            "review": progress.get("review")
            if mode == "deepseek" and not settings.assisted_planning
            else None,
            **(
                {"assist_suggestions": progress["assist_suggestions"]}
                if "assist_suggestions" in progress
                else {}
            ),
            "pending_information": progress["information_request"].model_dump(mode="json")
            if progress.get("information_request")
            else None,
            "research_rounds": progress.get("research_rounds", 0),
            "research_search_calls": max(
                progress.get("research_search_calls", 0),
                search_attempts,
            ),
            "research_fetch_calls": fetch_attempts,
            "hotel": hotel,
            "hotel_options": data["hotels"],
            "places": list(maps.places.values()),
            "must_visit_ids": [place["id"] for place in data.get("must_visit", [])],
            "routes": itinerary_routes,
            "route_table": route_rows,
            "ticket_status": ticket_status(measured),
            "opening_checks": opening_checks(
                req, data, measured, progress.get("research_requests", [])
            ),
            "pending_visit_facts": pending_visit_facts(req, data, measured),
            "pending_place_checks": data.get("pending_place_checks", []),
            **(
                {"weather_forecast": data["weather_forecast"]} if "weather_forecast" in data else {}
            ),
            "closed_visit_replacements": [
                {"original_place_id": original, "day": day, "replacement_place_id": replacement}
                for (original, day), replacement in confirmed_closed_replacements(
                    req, data, measured
                ).items()
            ],
            "ticket_checks": ticket_checks(
                req,
                measured,
                data,
                progress.get("research_requests", []),
                progress.get("research_facts", []),
            ),
            "daily_metrics": metrics,
            "timing_coverage": {
                "stop_count": len(measured.stops),
                "explicit_count": sum(s.transfer is not None for s in measured.stops),
            }
            if measured
            else None,
            "buffer_advisories": buffer_advisories(req, measured, data, maps, routes=route_rows)
            if measured and data.get("origin")
            else [],
            "preference_policy": "soft_targets_v1",
            "preference_deviations": preference_deviations(req, measured, data, maps, metrics)
            if measured and data.get("origin")
            else [],
            "costs": costs(req, result) if result else None,
            "issues": issues,
            "trace": trace,
            "usage": {
                "requests": model_usage.requests,
                "input_tokens": model_usage.input_tokens,
                "output_tokens": model_usage.output_tokens,
            }
            if model_usage.requests
            else None,
            "usage_observation": observation,
            "api_cost_estimate": api_cost,
            "error": error,
            "model": settings.model_for("planner")
            if mode == "deepseek"
            else "基于真实地图的约束排程",
            "thinking_configuration": settings.thinking_configuration()
            if mode == "deepseek"
            else None,
            "data_mode": (
                "本地硬要求预检 · 未调用外部服务"
                if not maps.calls and not model_usage.requests
                else "高德地点与路线预检 · 未调用模型"
                if mode == "deepseek" and not model_usage.requests
                else "真实高德＋" + ("DeepSeek" if mode == "deepseek" else "基础排程")
            ),
            "warnings": [
                "酒店推荐仅基于位置，房价、空房和房型待订房平台确认。",
                "预算只核对住宿与餐饮预留，交通与门票未知，不宣称总费用已满足。",
                "地点名称与馆区请核对；开放、预约、排队与实际交通仍需确认。",
            ],
            "map_calls": maps.calls,
            "created_at": datetime.now(UTC).isoformat(),
        }
