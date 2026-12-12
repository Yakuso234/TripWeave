"""Measure one local route choice before the planner puts times on a skeleton."""

from collections import Counter
from itertools import pairwise
from math import hypot, isfinite

from .maps import cached_route
from .route_evidence import route_table


def path_minutes(path, cache, mode):
    total = 0
    for start, end in pairwise(path):
        if start == end:
            continue
        route = cached_route(cache, start, end, mode)
        if route is None:
            return None
        total += route["duration_minutes"]
    return total


def _length(path, places):
    # Used only to shortlist a map lookup. Never presented as a travel time.
    try:
        points = [(float(places[p]["longitude"]), float(places[p]["latitude"])) for p in path]
    except KeyError, ValueError, TypeError:
        return None
    length = sum(hypot(x - a, y - b) for (x, y), (a, b) in pairwise(points))
    return length if isfinite(length) else None


def shortlist_tradeoff(req, skeleton, origin, places, cache, *, required, fixed, query_budget):
    """Return at most one same-day comparison between identical endpoint anchors."""
    if req.max_transport_minutes is None and req.pace != "relaxed":
        return None
    rows = route_table(req, skeleton, origin, cache)
    candidates = []
    for day in range(1, req.days + 1):
        day_rows = [row for row in rows if row["day"] == day]
        durations = [row["duration_minutes"] for row in day_rows]
        if not durations or None in durations:
            continue
        daily = sum(durations)
        if req.max_transport_minutes is not None and daily <= req.max_transport_minutes:
            continue
        stops = [stop for stop in skeleton.stops if stop.day == day]
        ids = [day_rows[0]["origin_id"], *(stop.place_id for stop in stops)]
        counts = Counter(ids)
        visits = sum(stop.kind in {"activity", "booking"} for stop in stops)
        movable = {
            index
            for index, stop in enumerate(stops, 1)
            if stop.kind == "activity" and counts[stop.place_id] == 1 and stop.place_id not in fixed
        }

        for index in range(1, len(stops)):
            if index not in movable:
                continue
            options = []
            if visits > 1 and ids[index] not in required:
                options.append(
                    ("omit_optional", ids[index - 1 : index + 2], [ids[index - 1], ids[index + 1]])
                )
            if index + 1 < len(stops) and index + 1 in movable:
                a, b, c, d = ids[index - 1 : index + 3]
                options.append(("swap_visits", [a, b, c, d], [a, c, b, d]))
            for change, current, alternative in options:
                original_legs = durations[index - 1 : index + len(current) - 2]
                if max(original_legs) < 30:
                    continue
                baseline = sum(original_legs)
                missing = [
                    (a, b)
                    for a, b in pairwise(alternative)
                    if a != b and cached_route(cache, a, b, req.transport) is None
                ]
                if len(missing) > query_budget:
                    continue
                measured = path_minutes(alternative, cache, req.transport)
                if measured is not None:
                    potential = baseline - measured
                else:
                    original_length = _length(current, places)
                    alternative_length = _length(alternative, places)
                    if not original_length or alternative_length is None:
                        continue
                    potential = baseline * (1 - alternative_length / original_length)
                if potential < 5:
                    continue
                # Preserve the visits if a plausible shorter ordering exists.
                rank = (change == "swap_visits", potential, -len(missing))
                packet = {
                    "day": day,
                    "change": change,
                    "current_path": current,
                    "alternative_path": alternative,
                    "current_minutes": baseline,
                    "current_day_minutes": daily,
                }
                candidates.append((rank, packet, missing))
    if candidates:
        _, packet, missing = max(candidates, key=lambda item: item[0])
        return packet, missing
    return None
