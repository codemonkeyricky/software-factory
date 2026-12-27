"""Choose which ready units start now, and say why a unit is waiting.

Both functions are pure: they read the ledger state and the config and
change neither. They never read files, the clock or the ledger module.
"""

from collections import Counter, defaultdict

INF = float("inf")


def _step_station(unit):
    """Return the station the unit is at now, or None when it has no such step."""
    route = unit.get("route") or []
    step = unit.get("step", 0)
    if 0 <= step < len(route):
        return route[step]
    return None


def _steps_left(unit):
    """Return how many steps the unit still has to run."""
    return len(unit.get("route") or []) - unit.get("step", 0)


def _wip(config, station):
    """Return the wip limit of a station (default 1)."""
    return config["stations"][station].get("wip", 1)


def _budget_used(state, config):
    """Return True when today's spend has reached the day budget. No budget means no cap."""
    day_usd = (config.get("budget") or {}).get("day_usd")
    if day_usd is None:
        return False
    return state.get("cost_today", 0) >= day_usd


def _closed_reason(state, config, station):
    """Return why a station takes nothing now, or None when it is open."""
    cfg = (config.get("stations") or {}).get(station)
    if cfg is None:
        return f"station {station} is not in factory.json."
    if cfg.get("kind") == "human":
        return f"station {station} waits for your answer."
    info = (state.get("stations") or {}).get(station) or {}
    if info.get("paused"):
        return f"station paused: {info.get('reason') or 'no reason given'}."
    if cfg.get("kind") == "agent" and _budget_used(state, config):
        return "daily budget used up."
    return None


def _turn_key(unit, prio, running, taken):
    """Sort key inside an equal group: goal priority, turn, unit priority, age."""
    goal = unit.get("goal")
    return (
        prio.get(goal, INF),
        running[goal] + taken[goal],
        unit.get("priority", 0),
        unit.get("created_seq", 0),
        unit["id"],
    )


def pick(state, config, now):
    """Return the steps to start now, as [{"unit","step","station"}].

    Ready units are grouped by steps left and station. Groups with fewer
    steps left come first, so units nearest the end of their route go
    first. Inside a group the goal priority, then the goal with fewest
    units running or picked, then unit priority and created_seq decide.
    `now` is kept for the shared interface; the choice does not use it.
    """
    units = state.get("units") or []
    running = Counter(u.get("goal") for u in units if u.get("state") == "working")
    busy = Counter(_step_station(u) for u in units if u.get("state") == "working")
    prio = {g["id"]: g.get("priority", 0) for g in state.get("goals") or []}
    groups = defaultdict(list)
    for unit in units:
        station = _step_station(unit)
        if unit.get("state") != "ready" or station is None:
            continue
        if _closed_reason(state, config, station) is None:
            groups[(_steps_left(unit), station)].append(unit)
    taken = Counter()
    free = {}
    picks = []
    for key in sorted(groups, key=lambda k: (k[0], str(k[1]))):
        station = key[1]
        if station not in free:
            free[station] = _wip(config, station) - busy[station]
        queue = groups[key]
        while free[station] > 0 and queue:
            best = min(queue, key=lambda u: _turn_key(u, prio, running, taken))
            queue.remove(best)
            taken[best.get("goal")] += 1
            free[station] -= 1
            picks.append({"unit": best["id"], "step": best.get("step", 0), "station": station})
    return picks


def _find_unit(state, unit_id):
    """Return the unit with this id from the state, or None."""
    for unit in state.get("units") or []:
        if unit.get("id") == unit_id:
            return unit
    return None


def _first_unfinished(unit, state):
    """Return the id of the first needed unit that is not done."""
    for need in unit.get("needs") or []:
        if need.startswith("unit:"):
            target = _find_unit(state, need[len("unit:"):])
            if target is None or target.get("state") != "done":
                return need[len("unit:"):]
    return "unknown"


def _ask_title(unit, state):
    """Return the title of the open ask this unit waits for."""
    needs = set(unit.get("needs") or [])
    for ask in state.get("asks") or []:
        if ask.get("state") != "open":
            continue
        if f"ask:{ask.get('id')}" in needs or ask.get("unit") == unit.get("id"):
            return ask.get("title") or ask.get("id")
    return _step_station(unit) or "unknown ask"


def blocked_reason(unit, state, config):
    """Return one sentence saying why the unit is not running, or "" if it is."""
    status = unit.get("state")
    if status in ("done", "working"):
        return ""
    if status == "dropped":
        return "dropped."
    if status == "stopped":
        return f"stopped: {unit.get('stopped_reason') or 'attempts used up'}."
    if status == "needs_human":
        return f"waits for your answer: {_ask_title(unit, state)}."
    if status == "blocked":
        return f"waits for unit {_first_unfinished(unit, state)}."
    if status == "ready":
        station = _step_station(unit)
        if station is None:
            return ""
        if any(p["unit"] == unit["id"] for p in pick(state, config, None)):
            return ""
        return _closed_reason(state, config, station) or "station full."
    return ""
