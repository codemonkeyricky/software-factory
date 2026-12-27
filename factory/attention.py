"""Open loops: work that nobody is handling and that does not wait on the user.

Pure functions over the state that ledger.load gives. No I/O.
"""

MAX_TEXT = 159  # under 160 characters
MAX_DOUBLINGS = 64
MIN_GAP_S = 60  # the least wait between two reviews, and the base of the failure gap


def _clip(text):
    """Return text as one line, cut to MAX_TEXT characters."""
    text = " ".join(str(text).split())
    if len(text) <= MAX_TEXT:
        return text
    return text[:MAX_TEXT - 3] + "..."


def _is_failed(review):
    """Return True when a review event is marked ok false."""
    return review.get("ok", True) is False


def _title(unit):
    """Return the unit's title, or its id when the title is missing."""
    return unit.get("title") or unit["id"]


def _changed_nothing(reviews, index):
    """Return True when reviews[index] saw nothing new and follows an earlier review."""
    if index == 0:
        return False
    review = reviews[index]
    return (review["seq"] == review["seq_seen"] + 1
            and review["seq_seen"] == reviews[index - 1]["seq"])


def open_loops(state):
    """Return the loops nobody handles, as [{"kind","id","text"}].

    Order: answered, stopped, paused, dead-need, review-failed; ledger order within each.
    """
    units = state.get("units") or []
    asks = state.get("asks") or []
    stations = state.get("stations") or {}
    reviews = state.get("reviews") or []
    by_id = {unit["id"]: unit for unit in units}
    loops = []

    for ask in asks:
        if ask["state"] != "answered":
            continue
        unit = by_id.get(ask.get("unit"))
        if ask["kind"] == "text" or (unit is not None and unit["state"] == "stopped"):
            loops.append({"kind": "answered", "id": ask["id"],
                          "text": _clip(f"Answer to {ask['title']} is ready: act on it")})

    covered = {ask.get("unit") for ask in asks if ask["state"] in ("open", "answered")}
    for unit in units:
        if unit["state"] != "stopped" or unit["id"] in covered:
            continue
        reason = unit.get("stopped_reason") or "no reason given"
        reason = reason[:1].lower() + reason[1:]
        loops.append({"kind": "stopped", "id": unit["id"],
                      "text": _clip(f'"{_title(unit)}" is stopped: {reason}')})

    for station_id, spec in stations.items():
        spec = spec or {}
        if spec.get("paused") and spec.get("by") == "conveyor":
            reason = spec.get("reason") or "no reason given"
            loops.append({"kind": "paused", "id": station_id,
                          "text": _clip(f"Station {station_id} is paused by the conveyor: {reason}")})

    dropped = {unit["id"] for unit in units if unit["state"] == "dropped"}
    for unit in units:
        if unit["state"] in ("done", "dropped"):
            continue
        for need in unit.get("needs") or []:
            if need.startswith("unit:") and need[len("unit:"):] in dropped:
                gone = by_id[need[len("unit:"):]]
                loops.append({"kind": "dead-need", "id": unit["id"],
                              "text": _clip(f'"{_title(unit)}" needs dropped unit "{_title(gone)}", '
                                            "so it can never start")})
                break

    if reviews and _is_failed(reviews[-1]):
        loops.append({"kind": "review-failed", "id": "review",
                      "text": "The last review failed: its summary says why."})
    return loops


def review_failures(state):
    """Return how many reviews at the end of the ledger have ok false."""
    count = 0
    for review in reversed(state.get("reviews") or []):
        if not _is_failed(review):
            break
        count += 1
    return count


def next_poll_s(state, every_s, max_every_s):
    """Return the seconds to wait after the last review before polling again, never under MIN_GAP_S.

    After n trailing failed reviews the wait is max(60, min(max_every_s, 60 * 2**n)).
    Otherwise it starts at every_s and doubles once for each trailing review that changed
    nothing, never above max_every_s.
    """
    failures = review_failures(state)
    if failures:
        gap = MIN_GAP_S * 2 ** min(failures, MAX_DOUBLINGS)
        return max(MIN_GAP_S, min(max_every_s, gap))
    reviews = state.get("reviews") or []
    doublings = 0
    for index in range(len(reviews) - 1, -1, -1):
        if not _changed_nothing(reviews, index):
            break
        doublings += 1
    doublings = min(doublings, MAX_DOUBLINGS)
    return max(MIN_GAP_S, every_s, min(every_s * (2 ** doublings), max_every_s))
