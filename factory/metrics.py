"""Flow metrics for the factory: pure functions over a ledger state."""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

CYCLE_WINDOW = 20
MIN_DONE_FOR_ETA = 3
TOP_FAILURES = 5
DAY = timedelta(hours=24)
WEEK = timedelta(days=7)
EARLIEST = datetime.min.replace(tzinfo=timezone.utc)
UNIT_PREFIX = "unit:"
ASK_PREFIX = "ask:"


def _when(text):
    """Parse an ISO time as an aware datetime; naive times count as UTC."""
    if not text:
        return None
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def _duration(run):
    """Seconds between a run's start and end, or None if either is missing."""
    started, ended = _when(run.get("started")), _when(run.get("ended"))
    if started is None or ended is None:
        return None
    return (ended - started).total_seconds()


def _station_cfg(config, station):
    """The config block of one station, empty if it is not configured."""
    return config.get("stations", {}).get(station, {})


def _station_ids(config):
    """Configured stations: default_route order first, then the rest."""
    stations = config.get("stations", {})
    first = [s for s in config.get("default_route", []) if s in stations]
    return first + [s for s in stations if s not in first]


def _is_human(config, station):
    """True when the station is a human station."""
    return _station_cfg(config, station).get("kind") == "human"


def _wip(config, station):
    """Parallel slots of a station, at least 1."""
    return max(1, int(_station_cfg(config, station).get("wip", 1)))


def _here(unit):
    """The station a unit is at now, or None when its route is finished."""
    route, step = unit.get("route", []), unit.get("step", 0)
    return route[step] if step < len(route) else None


def _ahead(unit, station):
    """How many of the unit's remaining steps run at the station."""
    return unit.get("route", [])[unit.get("step", 0):].count(station)


def _cycles(runs):
    """Median seconds of the last 20 passed runs per station."""
    passes = defaultdict(list)
    for run in runs:
        seconds = _duration(run)
        if run.get("result") == "pass" and seconds is not None:
            passes[run.get("station")].append((_when(run["ended"]), seconds))
    cycles = {}
    for station, items in passes.items():
        recent = sorted(items, key=lambda item: item[0])[-CYCLE_WINDOW:]
        cycles[station] = statistics.median(sec for _, sec in recent)
    return cycles


def _first_pass(runs):
    """Share of units whose first finished run at each station passed."""
    first = {}
    for run in sorted(runs, key=lambda r: _when(r.get("started")) or EARLIEST):
        if run.get("result") in ("pass", "fail") and run.get("ended"):
            first.setdefault((run.get("station"), run.get("unit")), run["result"])
    seen, passed = Counter(), Counter()
    for (station, _), result in first.items():
        seen[station] += 1
        if result == "pass":
            passed[station] += 1
    return {station: passed[station] / seen[station] for station in seen}


def _scores(units, config, cycles):
    """Work ahead times cycle over wip, for each non-human station with a cycle."""
    scores = {}
    for station in _station_ids(config):
        if _is_human(config, station) or station not in cycles:
            continue
        work = sum(_ahead(u, station) for u in units)
        if work:
            scores[station] = work * cycles[station] / _wip(config, station)
    return scores


def _worst(scores):
    """The station with the largest score as (station, score), or (None, None)."""
    if not scores:
        return None, None
    station = max(scores, key=scores.get)
    return station, scores[station]


def _filled_cycles(cycles, config):
    """Cycle per non-human station; unknown ones get the median of the known ones.

    Returns None when no station has a known cycle.
    """
    machines = [s for s in _station_ids(config) if not _is_human(config, s)]
    known = [cycles[s] for s in machines if s in cycles]
    if not known:
        return None
    fill = statistics.median(known)
    return {s: cycles.get(s, fill) for s in machines}


def _longest_route(units, filled):
    """Largest sum of cycle over the remaining steps of one unit."""
    totals = (
        sum(filled.get(s, 0) for s in u.get("route", [])[u.get("step", 0):])
        for u in units
    )
    return max(totals, default=0.0)


def _waiting(left):
    """Ids of left units that need a person: needs_human, stopped, or blocked only by those."""
    ids = {u["id"] for u in left}
    wait = {u["id"] for u in left if u.get("state") in ("needs_human", "stopped")}
    changed = True
    while changed:
        changed = False
        for unit in left:
            # The ledger names a unit it waits for as "unit:<id>" (asks as "ask:<id>").
            needs = [w[len(UNIT_PREFIX):] for w in unit.get("waiting_on", [])
                     if w.startswith(UNIT_PREFIX) and w[len(UNIT_PREFIX):] in ids]
            if (
                unit.get("state") == "blocked"
                and needs
                and unit["id"] not in wait
                and all(w in wait for w in needs)
            ):
                wait.add(unit["id"])
                changed = True
    return wait


def _bottleneck(left, config, cycles):
    """The worst machine station, or None when no unit is queued or working at a machine."""
    machines = {s for s in _station_ids(config) if not _is_human(config, s)}
    active = any(
        u.get("state") in ("ready", "working") and _here(u) in machines for u in left
    )
    if not active:
        return None
    station, _ = _worst(_scores(left, config, cycles))
    return station


def _passed_since(runs, since):
    """True when any run passed at or after the given time."""
    for run in runs:
        ended = _when(run.get("ended"))
        if run.get("result") == "pass" and ended and ended >= since:
            return True
    return False


def _eta(left, done_count, config, cycles, runs, now):
    """Estimated finish time as (ISO text or None, eta_reason)."""
    if not left:
        return None, "all done"
    if done_count < MIN_DONE_FOR_ETA:
        return None, "not enough data yet"
    wait = _waiting(left)
    if len(wait) == len(left):
        # a unit at a human station, or one waiting_on an unanswered ask ("ask:<id>"), holds an ask
        held_by_ask = any(u.get("state") == "needs_human"
                          or any(w.startswith(ASK_PREFIX) for w in u.get("waiting_on", []))
                          for u in left)
        return None, "waiting for you" if held_by_ask else "stopped units need a decision"
    if not _passed_since(runs, now - DAY):
        return None, "no recent progress"
    filled = _filled_cycles(cycles, config)
    if filled is None:
        return None, "not enough data yet"
    goable = [u for u in left if u["id"] not in wait]
    _, bottleneck_s = _worst(_scores(goable, config, filled))
    seconds = (bottleneck_s or 0.0) + _longest_route(goable, filled)
    reason = f"leaves out {len(wait)} units that wait for you" if wait else ""
    return (now + timedelta(seconds=seconds)).isoformat(), reason


def _top_failures(runs, now):
    """Most frequent failed checks in the last 7 days, up to five."""
    since = now - WEEK
    counts = Counter()
    for run in runs:
        ended = _when(run.get("ended"))
        if run.get("result") != "fail" or ended is None or ended < since:
            continue
        failed = [c.get("name") for c in run.get("checks") or [] if not c.get("ok")]
        for name in failed or ["command"]:
            counts[(run.get("station"), name)] += 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_FAILURES]
    return [{"station": s, "check": c, "count": n} for (s, c), n in ranked]


def _hour_floor(moment):
    """The start of the hour containing the moment."""
    return moment.replace(minute=0, second=0, microsecond=0)


def _done_by_hour(units, now):
    """Done units per hour for the last 24 hours, oldest first."""
    tz = now.tzinfo
    current = _hour_floor(now)
    starts = [current - timedelta(hours=h) for h in range(23, -1, -1)]
    counts = Counter()
    for unit in units:
        finished = _when(unit.get("finished_at"))
        if unit.get("state") == "done" and finished is not None:
            counts[_hour_floor(finished.astimezone(tz))] += 1
    return [{"hour": start.isoformat(), "done": counts[start]} for start in starts]


def _station_view(station, units, config, cycles, firsts):
    """The per-station numbers of the metrics output."""
    waiting_state = "needs_human" if _is_human(config, station) else "ready"
    return {
        "wip": _wip(config, station),
        "busy": sum(1 for u in units if u.get("state") == "working" and _here(u) == station),
        "queue": sum(1 for u in units if u.get("state") == waiting_state and _here(u) == station),
        "cycle_s": cycles.get(station),
        "first_pass": firsts.get(station),
    }


def compute(state, config, now):
    """Flow metrics: totals, per-station numbers, bottleneck, ETA, failures, hourly done."""
    units = [u for u in state.get("units", []) if u.get("state") != "dropped"]
    runs = state.get("runs", [])
    left = [u for u in units if u.get("state") != "done"]
    done = len(units) - len(left)
    cycles = _cycles(runs)
    firsts = _first_pass(runs)
    stations = {
        s: _station_view(s, units, config, cycles, firsts) for s in _station_ids(config)
    }
    bottleneck = _bottleneck(left, config, cycles)
    eta, reason = _eta(left, done, config, cycles, runs, now)
    return {
        "left": len(left),
        "done": done,
        "total": len(units),
        "eta": eta,
        "eta_reason": reason,
        "stations": stations,
        "bottleneck": bottleneck,
        "top_failures": _top_failures(runs, now),
        "done_by_hour": _done_by_hour(units, now),
    }


def _pct(share):
    """A share as a whole percentage, or n/a."""
    return "n/a" if share is None else f"{round(share * 100)}%"


def _finished_today(units, now):
    """Count of done units whose finish date is today in the clock's zone."""
    count = 0
    for unit in units:
        finished = _when(unit.get("finished_at"))
        if unit.get("state") == "done" and finished is not None:
            if finished.astimezone(now.tzinfo).date() == now.date():
                count += 1
    return count


def kaizen(state, config, now):
    """Plain-text state facts, at most 15 lines. No advice."""
    report = compute(state, config, now)
    units = state.get("units", [])
    lines = []
    station = report["bottleneck"]
    if station:
        view = report["stations"][station]
        lines.append(f"Bottleneck: {station} (cycle {view['cycle_s']} s, wip {view['wip']})")
    else:
        lines.append("Bottleneck: none known")
    rates = [f"{s} {_pct(v['first_pass'])}" for s, v in report["stations"].items()]
    lines.append("First pass: " + (", ".join(rates) or "no stations"))
    failures = report["top_failures"]
    lines.append("Top failures (7 days):" if failures else "Top failures (7 days): none")
    lines += [f"  {f['station']} / {f['check']}: {f['count']}" for f in failures]
    rescued = sum(1 for u in units if u.get("rescues", 0) > 0)
    lines.append(f"Units rescued: {rescued}")
    cost = state.get("cost_today") or 0.0
    finished = _finished_today(units, now)
    per_unit = f"{cost / finished:.2f} USD" if finished else "n/a"
    lines.append(f"Cost today: {cost:.2f} USD, per finished unit: {per_unit}")
    return "\n".join(lines)
