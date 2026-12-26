"""Tests for factory.schedule: pick and blocked_reason. No files, no clock."""

import copy
import time

from factory import schedule


def make_config(stations, day_usd=10):
    """Build a minimal factory.json dict."""
    return {"stations": stations, "budget": {"run_usd": 1, "day_usd": day_usd}}


def make_state(units, goals=(("g1", 0), ("g2", 0)), stations=None, cost_today=0, asks=()):
    """Build a minimal ledger.load-style state dict."""
    return {
        "units": units,
        "goals": [{"id": g, "priority": p} for g, p in goals],
        "stations": stations or {},
        "cost_today": cost_today,
        "asks": list(asks),
    }


def make_unit(uid, route=("a", "b"), step=0, state="ready", goal="g1",
              priority=0, created_seq=1, **extra):
    """Build a unit dict with the fields the scheduler reads."""
    unit = {
        "id": uid, "goal": goal, "route": list(route), "step": step,
        "state": state, "priority": priority, "created_seq": created_seq,
        "needs": [],
    }
    unit.update(extra)
    return unit


AGENT_CFG = make_config({
    "a": {"kind": "script", "command": ["x"], "wip": 1},
    "s": {"kind": "script", "wip": 1},
})


def ids(picks):
    """Return the unit ids of a pick result, in order."""
    return [p["unit"] for p in picks]


def test_wip_counts_running_units():
    config = make_config({"a": {"kind": "script", "wip": 2}})
    state = make_state([
        make_unit("run", route=["a"], state="working"),
        make_unit("u1", route=["a"], created_seq=2),
        make_unit("u2", route=["a"], created_seq=3),
    ])
    assert ids(schedule.pick(state, config, 0)) == ["u1"]


def test_paused_station_takes_nothing():
    config = make_config({"a": {"kind": "script", "wip": 4}})
    state = make_state(
        [make_unit("u1", route=["a"])],
        stations={"a": {"paused": True, "reason": "jam"}},
    )
    assert schedule.pick(state, config, 0) == []


def test_human_station_never_picked():
    config = make_config({"a": {"kind": "human", "wip": 4}})
    state = make_state([make_unit("u1", route=["a"])])
    assert schedule.pick(state, config, 0) == []


def test_budget_blocks_agent_but_not_script():
    config = make_config({
        "agent": {"kind": "agent", "wip": 4, "prompt": "p.md"},
        "script": {"kind": "script", "wip": 4},
    })
    state = make_state(
        [
            make_unit("x", route=["agent"]),
            make_unit("y", route=["script"], created_seq=2),
        ],
        cost_today=10,
    )
    assert ids(schedule.pick(state, config, 0)) == ["y"]


def test_nearest_the_end_first():
    config = make_config({"s": {"kind": "script", "wip": 1}})
    state = make_state([
        make_unit("A", route=["s", "t"], step=0, created_seq=1),
        make_unit("B", route=["u", "s"], step=1, created_seq=2),
    ])
    picks = schedule.pick(state, config, 0)
    assert picks == [{"unit": "B", "step": 1, "station": "s"}]


def test_goal_priority_first():
    config = make_config({"a": {"kind": "script", "wip": 1}})
    state = make_state(
        [
            make_unit("U1", route=["a"], goal="g1", created_seq=1),
            make_unit("U2", route=["a"], goal="g2", created_seq=2),
        ],
        goals=(("g1", 2), ("g2", 1)),
    )
    assert ids(schedule.pick(state, config, 0)) == ["U2"]


def test_two_equal_goals_share_slots():
    config = make_config({"a": {"kind": "script", "wip": 4}})
    units = []
    for i in range(4):
        units.append(make_unit(f"a{i}", route=["a"], goal="g1", created_seq=i + 1))
        units.append(make_unit(f"b{i}", route=["a"], goal="g2", created_seq=i + 10))
    picked = schedule.pick(make_state(units), config, 0)
    goal_of = {u["id"]: u["goal"] for u in units}
    goals = [goal_of[p["unit"]] for p in picked]
    assert len(picked) == 4
    assert goals.count("g1") == 2
    assert goals.count("g2") == 2


def test_stable_order_by_created_seq():
    config = make_config({"a": {"kind": "script", "wip": 2}})
    state = make_state([
        make_unit("third", route=["a"], created_seq=3),
        make_unit("first", route=["a"], created_seq=1),
        make_unit("second", route=["a"], created_seq=2),
    ])
    assert ids(schedule.pick(state, config, 0)) == ["first", "second"]


def test_inputs_unchanged():
    config = make_config({
        "a": {"kind": "script", "wip": 2},
        "h": {"kind": "human", "wip": 1},
    })
    state = make_state(
        [
            make_unit("u1", route=["a"], created_seq=1),
            make_unit("u2", route=["h"], state="needs_human", created_seq=2),
            make_unit("u3", route=["a", "a"], state="blocked", needs=["unit:u1"]),
        ],
        stations={"a": {"paused": False, "reason": None}},
    )
    state_before = copy.deepcopy(state)
    config_before = copy.deepcopy(config)
    schedule.pick(state, config, 0)
    for unit in state["units"]:
        schedule.blocked_reason(unit, state, config)
    assert state == state_before
    assert config == config_before


def test_every_reason_text():
    config = make_config({
        "a": {"kind": "script", "wip": 1},
        "agent": {"kind": "agent", "wip": 4},
        "h": {"kind": "human", "wip": 1},
    })
    asks = [{"id": "q1", "title": "Approve layout", "state": "open", "unit": None}]
    state = make_state(
        [
            make_unit("done1", route=["a"], state="done"),
            make_unit("dropped1", route=["a"], state="dropped"),
            make_unit("running", route=["a"], state="working"),
            make_unit("waiter", route=["a"], state="blocked", needs=["unit:running"]),
            make_unit("asker", route=["h"], state="needs_human", needs=["ask:q1"]),
            make_unit("stop", route=["a"], state="stopped", stopped_reason="lint failed"),
            make_unit("picked", route=["a"], created_seq=0),
            make_unit("full", route=["a"], created_seq=3),
        ],
        stations={"a": {"paused": False, "reason": None}},
        cost_today=0,
        asks=asks,
    )
    config["stations"]["a"]["wip"] = 2
    expected = {
        "done1": "",
        "dropped1": "dropped.",
        "running": "",
        "waiter": "waits for unit running.",
        "asker": "waits for your answer: Approve layout.",
        "stop": "stopped: lint failed.",
        "full": "station full.",
        "picked": "",
    }
    for unit in state["units"]:
        if unit["id"] in expected:
            assert schedule.blocked_reason(unit, state, config) == expected[unit["id"]], unit["id"]


def test_reason_paused_budget_and_empty_station():
    config = make_config({
        "a": {"kind": "script", "wip": 1},
        "agent": {"kind": "agent", "wip": 4},
    })
    paused_state = make_state(
        [make_unit("p", route=["a"])],
        stations={"a": {"paused": True, "reason": "disk full"}},
    )
    assert schedule.blocked_reason(paused_state["units"][0], paused_state, config) == \
        "station paused: disk full."
    budget_state = make_state([make_unit("b", route=["agent"])], cost_today=10)
    assert schedule.blocked_reason(budget_state["units"][0], budget_state, config) == \
        "daily budget used up."


def test_thousand_units_under_a_fifth_second():
    stations = {f"s{i}": {"kind": "script", "wip": 4} for i in range(4)}
    config = make_config(stations)
    units = [
        make_unit(f"u{i}", route=[f"s{i % 4}"], goal=f"g{i % 5}",
                  created_seq=i, priority=i % 3)
        for i in range(1000)
    ]
    state = make_state(units, goals=[(f"g{i}", i) for i in range(5)])
    start = time.perf_counter()
    picks = schedule.pick(state, config, 0)
    elapsed = time.perf_counter() - start
    assert len(picks) == 16
    assert elapsed < 0.2


def test_no_budget_means_no_day_cap():
    config = {"stations": {"agent": {"kind": "agent", "command": ["x"], "wip": 2}}}
    state = make_state([make_unit("u1", route=["agent"]), make_unit("u2", route=["agent"])],
                       cost_today=1000)
    assert sorted(ids(schedule.pick(state, config, 0))) == ["u1", "u2"]
    assert schedule.blocked_reason(state["units"][0], state, config) == ""


def test_no_budget_means_no_day_cap_with_a_full_station():
    config = {"stations": {"agent": {"kind": "agent", "command": ["x"], "wip": 1}}}
    state = make_state([make_unit("u1", route=["agent"]), make_unit("u2", route=["agent"])],
                       cost_today=1000)
    picked = ids(schedule.pick(state, config, 0))
    assert len(picked) == 1
    waiting = next(u for u in state["units"] if u["id"] != picked[0])
    assert schedule.blocked_reason(waiting, state, config) == "station full."


def test_budget_without_day_usd_means_no_day_cap():
    config = {"stations": {"agent": {"kind": "agent", "command": ["x"], "wip": 1}},
              "budget": {"run_usd": 1}}
    state = make_state([make_unit("u1", route=["agent"])], cost_today=1000)
    assert ids(schedule.pick(state, config, 0)) == ["u1"]
    assert schedule.blocked_reason(state["units"][0], state, config) == ""
