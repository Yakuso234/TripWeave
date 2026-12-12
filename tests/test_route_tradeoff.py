from datetime import date

import pytest

from tripweave.domain import Requirements
from tripweave.draft_contracts import SkeletonProposal, SkeletonStop
from tripweave.route_tradeoff import path_minutes, shortlist_tradeoff


def case(*, limit=30, ids=("B", "A", "end"), costs=(40, 20, 35)):
    # On a straight street the skeleton doubles back from B to A.
    ids_on_street = ["start", "A", "B", "end"]
    places = {
        pid: {"longitude": 120 + i / 100, "latitude": 30} for i, pid in enumerate(ids_on_street)
    }
    req = Requirements(date=date(2026, 12, 10), transport="walking", max_transport_minutes=limit)
    skeleton = SkeletonProposal(
        stops=[
            SkeletonStop(
                day=1,
                place_id=pid,
                kind="activity" if pid != "end" else "departure",
                duration_minutes=60,
                rationale="游览或返站",
            )
            for pid in ids
        ],
        query_requests=[],
        information_needs=[],
    )
    cache = {
        (a, b, "walking"): {"duration_minutes": cost}
        for a, b, cost in zip(("start", *ids[:-1]), ids, costs, strict=True)
    }
    return req, skeleton, "start", places, cache


def test_reorder_before_an_optional_omission_and_return_all_directed_legs():
    data = case()
    packet, missing = shortlist_tradeoff(*data, required={"B"}, fixed=set(), query_budget=3)
    assert packet["change"] == "swap_visits"
    assert packet["current_path"] == ["start", "B", "A", "end"]
    assert packet["alternative_path"] == ["start", "A", "B", "end"]
    assert packet["current_minutes"] == packet["current_day_minutes"] == 95
    assert missing == [("start", "A"), ("A", "B"), ("B", "end")]
    assert path_minutes(packet["alternative_path"], data[-1], "walking") is None


@pytest.mark.parametrize("constraint", ["goal_met", "short_legs", "budget", "fixed", "unknown"])
def test_skip_unnecessary_or_unverified_comparisons(constraint):
    data = case(
        limit=100 if constraint == "goal_met" else 30,
        costs=(15, 15, 15) if constraint == "short_legs" else (40, 20, 35),
    )
    if constraint == "unknown":
        data[-1].pop(("A", "end", "walking"))
    assert (
        shortlist_tradeoff(
            *data,
            required={"A", "B"},
            fixed={"A"} if constraint == "fixed" else set(),
            query_budget=0 if constraint == "budget" else 3,
        )
        is None
    )


def test_cached_alternative_needs_no_budget_and_single_visit_must_stay():
    data = case()
    for a, b in [("start", "A"), ("A", "B"), ("B", "end")]:
        data[-1][a, b, "walking"] = {"duration_minutes": 10}
    packet, missing = shortlist_tradeoff(*data, required={"B"}, fixed=set(), query_budget=0)
    assert missing == []
    assert path_minutes(packet["alternative_path"], data[-1], "walking") == 30
    assert (
        shortlist_tradeoff(
            *case(ids=("B", "end"), costs=(40, 20)), required=set(), fixed=set(), query_budget=3
        )
        is None
    )
