"""Tests for factory.metrics, on hand-built state dicts only."""

import copy
import random
import time
from datetime import datetime, timedelta, timezone

import json

from factory import ledger, metrics

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
CONFIG = {
    "default_route": ["a", "b"],
    "stations": {
        "a": {"kind": "script", "wip": 1},
        "b": {"kind": "script", "wip": 2},
        "h": {"kind": "human", "wip": 1},
    },
}


def iso(delta):
    """An ISO time at a fixed offset from NOW."""
    return (NOW + delta).isoformat()


def unit(uid, state="ready", route=("a", "b"), step=0, waiting_on=(), finished=None, rescues=0):
    """A unit dict with the fields the metrics read."""
    return {
        "id": uid,
        "state": state,
        "route": list(route),
        "step": step,
        "waiting_on": list(waiting_on),
        "finished_at": finished,
        "rescues": rescues,
    }


def run(station, result="pass", seconds=10, ago=timedelta(hours=1), unit_id="x", checks=None):
    """A run that ended `ago` before NOW and lasted `seconds`."""
    ended = NOW - ago
    return {
        "unit": unit_id,
        "station": station,
        "result": result,
        "started": (ended - timedelta(seconds=seconds)).isoformat(),
        "ended": ended.isoformat(),
        "checks": checks or [],
    }


def done_units(count=3, ago=timedelta(hours=2)):
    """Finished units, all done today."""
    return [unit(f"d{i}", state="done", step=2, finished=iso(-ago)) for i in range(count)]


def base_state():
    """Three done units, two ready units, cycles a=10 s and b=20 s."""
    runs = [run("a", seconds=10) for _ in range(3)] + [run("b", seconds=20) for _ in range(3)]
    return {"units": done_units() + [unit("p1"), unit("p2")], "runs": runs, "cost_today": 0.0}


def test_empty_state():
    result = metrics.compute({"units": [], "runs": []}, CONFIG, NOW)
    assert result["left"] == 0
    assert result["done"] == 0
    assert result["total"] == 0
    assert result["eta"] is None
    assert result["eta_reason"] == "all done"
    assert result["bottleneck"] is None
    assert result["top_failures"] == []
    assert len(result["done_by_hour"]) == 24
    assert all(entry["done"] == 0 for entry in result["done_by_hour"])
    assert list(result["stations"]) == ["a", "b", "h"]
    assert result["stations"]["a"] == {
        "wip": 1, "busy": 0, "queue": 0, "cycle_s": None, "first_pass": None,
    }
    assert metrics.kaizen({"units": [], "runs": []}, CONFIG, NOW)


def test_totals_leave_out_dropped_units():
    state = {
        "units": done_units(1) + [unit("p1"), unit("x1", state="dropped")],
        "runs": [],
    }
    result = metrics.compute(state, CONFIG, NOW)
    assert result["total"] == 2
    assert result["done"] == 1
    assert result["left"] == 1


def test_station_order_follows_route_then_rest():
    config = {
        "default_route": ["b"],
        "stations": {"a": {}, "b": {}, "h": {"kind": "human"}},
    }
    result = metrics.compute({"units": [], "runs": []}, config, NOW)
    assert list(result["stations"]) == ["b", "a", "h"]


def test_busy_and_queue_for_script_and_human_stations():
    units = [
        unit("w", state="working", route=("a", "b"), step=0),
        unit("r1", state="ready", route=("a", "b"), step=0),
        unit("r2", state="ready", route=("a", "b"), step=1),
        unit("n", state="needs_human", route=("a", "h"), step=1),
    ]
    stations = metrics.compute({"units": units, "runs": []}, CONFIG, NOW)["stations"]
    assert stations["a"]["busy"] == 1
    assert stations["a"]["queue"] == 1
    assert stations["b"]["queue"] == 1
    assert stations["b"]["busy"] == 0
    assert stations["h"]["queue"] == 1


def test_cycle_is_median_of_last_20_passes():
    runs = [run("a", seconds=1000, ago=timedelta(hours=30 + i)) for i in range(5)]
    runs += [run("a", seconds=10, ago=timedelta(hours=i + 1)) for i in range(20)]
    runs += [run("a", result="fail", seconds=500, ago=timedelta(minutes=5))]
    runs += [run("a", result="lost", seconds=500, ago=timedelta(minutes=6))]
    result = metrics.compute({"units": [], "runs": runs}, CONFIG, NOW)
    assert result["stations"]["a"]["cycle_s"] == 10


def test_first_pass_ignores_lost_and_uses_first_finished_run():
    runs = [
        run("a", result="lost", unit_id="u1", ago=timedelta(hours=3)),
        run("a", result="pass", unit_id="u1", ago=timedelta(hours=2)),
        run("a", result="fail", unit_id="u2", ago=timedelta(hours=4)),
        run("a", result="pass", unit_id="u2", ago=timedelta(hours=1)),
    ]
    result = metrics.compute({"units": [], "runs": runs}, CONFIG, NOW)
    assert result["stations"]["a"]["first_pass"] == 0.5
    assert result["stations"]["b"]["first_pass"] is None


def test_bottleneck_is_largest_work_ahead_times_cycle_over_wip():
    state = base_state()
    state["units"].append(unit("p3", route=("b",)))
    result = metrics.compute(state, CONFIG, NOW)
    # a: 2 steps * 10 s / wip 1 = 20; b: 3 steps * 20 s / wip 2 = 30
    assert result["bottleneck"] == "b"


def test_bottleneck_none_without_cycles_or_work():
    no_cycles = {"units": [unit("p1")], "runs": []}
    assert metrics.compute(no_cycles, CONFIG, NOW)["bottleneck"] is None
    nothing_left = {"units": done_units(), "runs": base_state()["runs"]}
    assert metrics.compute(nothing_left, CONFIG, NOW)["bottleneck"] is None


def test_eta_is_now_plus_bottleneck_plus_longest_route():
    result = metrics.compute(base_state(), CONFIG, NOW)
    # bottleneck a: 2 * 10 = 20 s; longest route a + b = 30 s
    assert result["eta"] == (NOW + timedelta(seconds=50)).isoformat()
    assert result["eta_reason"] == ""


def test_eta_with_bottleneck_work_from_b():
    state = base_state()
    state["units"].append(unit("p3", route=("b",)))
    result = metrics.compute(state, CONFIG, NOW)
    # bottleneck b: 3 * 20 / 2 = 30 s; longest route a + b = 30 s
    assert result["eta"] == (NOW + timedelta(seconds=60)).isoformat()


def test_eta_not_enough_data_until_three_done():
    state = {"units": done_units(2) + [unit("p1")], "runs": base_state()["runs"]}
    result = metrics.compute(state, CONFIG, NOW)
    assert result["eta"] is None
    assert result["eta_reason"] == "not enough data yet"


def test_eta_not_enough_data_without_cycle_times():
    runs = [
        {"unit": "x", "station": "a", "result": "pass", "started": None, "ended": iso(-timedelta(hours=1))}
    ]
    state = {"units": done_units() + [unit("p1")], "runs": runs}
    result = metrics.compute(state, CONFIG, NOW)
    assert result["eta"] is None
    assert result["eta_reason"] == "not enough data yet"


def test_eta_all_done():
    result = metrics.compute({"units": done_units(), "runs": base_state()["runs"]}, CONFIG, NOW)
    assert result["eta"] is None
    assert result["eta_reason"] == "all done"


def test_eta_waiting_for_you_when_every_left_unit_waits():
    units = done_units() + [
        unit("n1", state="needs_human", route=("a", "h"), step=1),
        unit("b1", state="blocked", waiting_on=("unit:n1",)),
    ]
    state = {"units": units, "runs": base_state()["runs"]}
    result = metrics.compute(state, CONFIG, NOW)
    assert result["eta"] is None
    assert result["eta_reason"] == "waiting for you"


def test_eta_stopped_unit_needs_a_decision_not_a_question():
    # a stopped unit holds no open ask, so the finish line must not say "waiting for you"
    units = done_units() + [unit("s1", state="stopped")]
    result = metrics.compute({"units": units, "runs": base_state()["runs"]}, CONFIG, NOW)
    assert result["eta_reason"] == "stopped units need a decision"


def test_eta_leaves_out_units_that_wait_for_you():
    units = done_units() + [
        unit("p1"),
        unit("n1", state="needs_human", route=("a", "h"), step=1),
        unit("b1", state="blocked", waiting_on=("unit:n1",)),
    ]
    result = metrics.compute({"units": units, "runs": base_state()["runs"]}, CONFIG, NOW)
    # only p1 goes on: a = 1 * 10 / 1 = 10 s, b = 1 * 20 / 2 = 10 s; route a + b = 30 s
    assert result["eta"] == (NOW + timedelta(seconds=40)).isoformat()
    assert result["eta_reason"] == "leaves out 2 units that wait for you"


def test_eta_no_recent_progress_after_24_hours():
    runs = [run("a", seconds=10, ago=timedelta(hours=25)) for _ in range(3)]
    runs += [run("b", seconds=20, ago=timedelta(hours=25)) for _ in range(3)]
    result = metrics.compute({"units": done_units() + [unit("p1")], "runs": runs}, CONFIG, NOW)
    assert result["eta"] is None
    assert result["eta_reason"] == "no recent progress"


def test_top_failures_counts_checks_and_command_last_7_days():
    runs = [
        run("a", result="fail", ago=timedelta(hours=1), checks=[{"name": "lint", "ok": False}, {"name": "unit", "ok": True}]),
        run("a", result="fail", ago=timedelta(hours=2)),
        run("b", result="fail", ago=timedelta(days=2), checks=[{"name": "lint", "ok": False}]),
        run("b", result="fail", ago=timedelta(days=3), checks=[{"name": "lint", "ok": False}]),
        run("a", result="fail", ago=timedelta(days=8), checks=[{"name": "old", "ok": False}]),
        run("a", result="lost", ago=timedelta(hours=1)),
    ]
    result = metrics.compute({"units": [], "runs": runs}, CONFIG, NOW)
    assert result["top_failures"] == [
        {"station": "b", "check": "lint", "count": 2},
        {"station": "a", "check": "command", "count": 1},
        {"station": "a", "check": "lint", "count": 1},
    ]


def test_top_failures_capped_at_five():
    runs = [run("a", result="fail", checks=[{"name": f"c{i}", "ok": False}]) for i in range(7)]
    result = metrics.compute({"units": [], "runs": runs}, CONFIG, NOW)
    assert len(result["top_failures"]) == 5


def test_done_by_hour_buckets_last_24_hours():
    units = [
        unit("d1", state="done", finished=iso(timedelta(minutes=-30))),
        unit("d2", state="done", finished=iso(timedelta(hours=-1, minutes=-45))),
        unit("d3", state="done", finished=iso(timedelta(hours=-25))),
    ]
    hours = metrics.compute({"units": units, "runs": []}, CONFIG, NOW)["done_by_hour"]
    assert len(hours) == 24
    assert hours[-1]["hour"] == "2026-12-26T12:00:00+00:00"
    assert hours[0]["hour"] == "2026-12-25T13:00:00+00:00"
    counts = {entry["hour"]: entry["done"] for entry in hours}
    assert counts["2026-12-26T11:00:00+00:00"] == 1
    assert counts["2026-12-26T10:00:00+00:00"] == 1
    assert sum(counts.values()) == 2


def test_kaizen_is_short_and_states_facts():
    state = base_state()
    state["cost_today"] = 3.0
    text = metrics.kaizen(state, CONFIG, NOW)
    lines = text.splitlines()
    assert len(lines) <= 15
    assert lines[0].startswith("Bottleneck: a")
    assert "Cost today: 3.00 USD, per finished unit: 1.00 USD" in lines
    assert "Units rescued: 0" in lines


def test_kaizen_counts_rescued_units():
    state = base_state()
    state["units"][0]["rescues"] = 2
    assert "Units rescued: 1" in metrics.kaizen(state, CONFIG, NOW).splitlines()


def test_compute_does_not_change_inputs():
    state = base_state()
    before = copy.deepcopy(state)
    metrics.compute(state, CONFIG, NOW)
    metrics.kaizen(state, CONFIG, NOW)
    assert state == before


def test_thousand_units_and_five_thousand_runs_under_half_second():
    rng = random.Random(1)
    units = [
        unit(f"u{i}", state="done" if i % 2 else "ready", step=2 if i % 2 else 0,
             finished=iso(-timedelta(minutes=i % 600)) if i % 2 else None)
        for i in range(1000)
    ]
    runs = [
        run(rng.choice(["a", "b"]), seconds=rng.randint(5, 60), ago=timedelta(minutes=rng.randint(1, 600)),
            unit_id=f"u{i % 1000}", result=rng.choice(["pass", "pass", "fail"]))
        for i in range(5000)
    ]
    state = {"units": units, "runs": runs, "cost_today": 1.0}
    start = time.perf_counter()
    metrics.compute(state, CONFIG, NOW)
    metrics.kaizen(state, CONFIG, NOW)
    assert time.perf_counter() - start < 0.5


def start(run_id, uid, step, station, pid=1, attempt=1):
    return {"type": "step_start", "unit": uid, "step": step, "station": station,
            "run": run_id, "attempt": attempt, "pid": pid, "pid_start": 77}


def end(run_id, result, goto, note=""):
    return {"type": "step_end", "run": run_id, "result": result, "checks": [],
            "cost_usd": 0.0, "note": note, "goto": goto}


def test_bottleneck_none_when_nothing_queued_or_working_at_a_machine_or_working_at_a_machine():
    # n1 waits at the human station "h"; b1 is blocked and has machine steps still ahead.
    units = done_units() + [
        unit("n1", state="needs_human", route=("a", "h"), step=1),
        unit("b1", state="blocked", waiting_on=("unit:n1",)),
    ]
    result = metrics.compute({"units": units, "runs": base_state()["runs"]}, CONFIG, NOW)
    assert result["bottleneck"] is None
    assert result["stations"]["a"]["queue"] == 0 and result["stations"]["a"]["busy"] == 0


def test_eta_waiting_for_you_on_settled_demo_from_real_ledger(tmp_path):
    config = {
        "default_route": ["build", "ship"],
        "stations": {"build": {"kind": "script", "wip": 2}, "ship": {"kind": "human", "wip": 1}},
    }
    (tmp_path / "factory.json").write_text(json.dumps(config), encoding="utf-8")

    def add(events):
        ledger.append(tmp_path, events, "conveyor")

    def one_step(uid, route, needs=None):
        event = {"type": "unit", "id": uid, "goal": "g1", "title": "Unit " + uid, "route": route}
        if needs is not None:
            event["needs"] = needs
        return event

    add([{"type": "goal", "id": "g1", "title": "Goal", "priority": 1}])
    for i in range(8):
        uid = f"d{i}"
        add([one_step(uid, ["build"]), start(f"r-{uid}", uid, 0, "build", pid=10 + i),
             end(f"r-{uid}", "pass", 1)])
    # S stops after two failed attempts at build.
    add([one_step("S", ["build"]), start("r-S1", "S", 0, "build", pid=40),
         end("r-S1", "fail", 0, note="boom"), start("r-S2", "S", 0, "build", pid=41, attempt=2),
         end("r-S2", "fail", None, note="boom")])
    add([one_step("B1", ["build"], needs=["unit:S"])])
    add([one_step("H", ["build", "ship"]), start("r-H", "H", 0, "build", pid=50),
         end("r-H", "pass", 1)])
    add([one_step("B2", ["build"], needs=["unit:H"])])

    state = ledger.load(tmp_path)
    states = {u["id"]: u["state"] for u in state["units"]}
    assert states["S"] == "stopped" and states["H"] == "needs_human"
    assert states["B1"] == "blocked" and states["B2"] == "blocked"
    assert next(u for u in state["units"] if u["id"] == "B1")["waiting_on"] == ["unit:S"]
    result = metrics.compute(state, config, datetime.now(timezone.utc))
    assert result["left"] == 4 and result["done"] == 8
    assert result["eta"] is None
    assert result["eta_reason"] == "waiting for you"


def test_eta_stopped_units_need_a_decision_when_no_ask_holds_them():
    units = done_units() + [
        unit("s1", state="stopped"),
        unit("b1", state="blocked", waiting_on=("unit:s1",)),
    ]
    result = metrics.compute({"units": units, "runs": base_state()["runs"]}, CONFIG, NOW)
    assert result["eta"] is None
    assert result["eta_reason"] == "stopped units need a decision"
