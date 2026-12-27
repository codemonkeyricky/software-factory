"""Tests for factory/ledger.py: rules, replay, all-or-nothing appends, waiting and speed."""

import json
import multiprocessing
import threading
import time

import pytest

from factory import ledger
from factory.ledger import LedgerError

STATIONS = {
    "plan": {"kind": "agent"},
    "build": {"kind": "script"},
    "ship": {"kind": "human"},
}
FAILED_CHECK = [{"name": "unit", "ok": False, "exit": 1, "seconds": 0.5, "tail": "boom"}]


@pytest.fixture
def root(tmp_path):
    config = {"stations": STATIONS, "default_route": ["plan", "build", "ship"]}
    (tmp_path / "factory.json").write_text(json.dumps(config), encoding="utf-8")
    return tmp_path


def add(root, events, by="conveyor"):
    """Append events as by and return what was written."""
    return ledger.append(root, events, by)


def ledger_bytes(root):
    """Return the raw ledger file bytes."""
    return ledger.ledger_file(root).read_bytes()


def unit_state(root, uid):
    """Return the derived view of one unit."""
    return next(u for u in ledger.load(root)["units"] if u["id"] == uid)


def goal(gid="g1", priority=1):
    return {"type": "goal", "id": gid, "title": "Goal " + gid, "priority": priority}


def unit(uid, route=None, needs=None, goal_id="g1"):
    event = {"type": "unit", "id": uid, "goal": goal_id, "title": "Unit " + uid}
    if route is not None:
        event["route"] = route
    if needs is not None:
        event["needs"] = needs
    return event


def ask_event(aid, uid=None, kind="approve"):
    return {"type": "ask", "id": aid, "title": "Title " + aid, "question": "Proceed?",
            "kind": kind, "unit": uid}


def answer(aid, rev, value, note=""):
    return {"type": "answer", "ask": aid, "rev": rev, "answer": value, "note": note}


def ask_close(aid, outcome="done"):
    return {"type": "ask_close", "ask": aid, "outcome": outcome}


def start(run, uid, step, station, pid=1234, attempt=1, pid_start=77):
    return {"type": "step_start", "unit": uid, "step": step, "station": station,
            "run": run, "attempt": attempt, "pid": pid, "pid_start": pid_start}


def progress(run, done=1, total=4, note=""):
    return {"type": "progress", "run": run, "done": done, "total": total, "note": note}


def end(run, result, goto, note="", checks=None, cost=0.0):
    return {"type": "step_end", "run": run, "result": result, "checks": checks or [],
            "cost_usd": cost, "note": note, "goto": goto}


def retry(uid, from_step, note):
    return {"type": "unit_retry", "id": uid, "note": note, "from_step": from_step}


def envelope(seq, event):
    """Return a full stored line for event at line number seq."""
    return {"v": 1, "seq": seq, "ts": "2026-12-26T10:00:00Z", "by": "conveyor", **event}


BASE = ("conveyor", [goal(), unit("a", ["build"]), unit("b", ["build"])])
RUN_A = ("conveyor", [start("r1", "a", 0, "build")])
ASK_Q = ("conveyor", [ask_event("q")])

CASES = [
    pytest.param([BASE], ("conveyor", [unit("x", ["build"], goal_id="nope")]),
                 "unknown goal", id="unknown-goal"),
    pytest.param([BASE], ("conveyor", [unit("a", ["build"], goal_id="nope")]),
                 "unknown goal nope", id="unknown-goal-on-update"),
    pytest.param([BASE], ("conveyor", [unit("x", ["nope"])]),
                 "unknown station", id="unknown-station-in-route"),
    pytest.param([BASE], ("conveyor", [unit("x", [])]), "empty route", id="empty-route"),
    pytest.param([BASE], ("conveyor", [{"type": "unit", "id": "x", "goal": "g1"}]),
                 "needs goal and title", id="new-unit-needs-title"),
    pytest.param([BASE], ("conveyor", [start("r1", "zz", 0, "build")]),
                 "unknown unit", id="step-start-unknown-unit"),
    pytest.param([BASE], ("conveyor", [start("r1", "a", 0, "plan")]),
                 "wrong station", id="wrong-station"),
    pytest.param([BASE], ("conveyor", [start("r1", "a", 1, "build")]),
                 "wrong step", id="wrong-step"),
    pytest.param([BASE, ("conveyor", [start("r1", "a", 0, "build"), end("r1", "pass", 1)])],
                 ("conveyor", [unit("a", ["plan", "build"])]),
                 "is fixed once started", id="route-change-after-start"),
    pytest.param([("conveyor", [goal(), unit("a", ["build"]),
                                unit("b", ["build"], needs=["unit:a"])])],
                 ("conveyor", [start("r1", "b", 0, "build")]),
                 "not ready", id="step-start-blocked-unit"),
    pytest.param([BASE, RUN_A], ("conveyor", [start("r2", "a", 0, "build")]),
                 "not ready", id="step-start-working-unit"),
    pytest.param([BASE, RUN_A], ("conveyor", [start("r1", "b", 0, "build")]),
                 "already exists", id="duplicate-run"),
    pytest.param([BASE], ("conveyor", [progress("nope")]), "unknown run", id="progress-unknown-run"),
    pytest.param([BASE, RUN_A, ("conveyor", [end("r1", "lost", 0)])],
                 ("conveyor", [progress("r1")]), "is not open", id="progress-closed-run"),
    pytest.param([BASE, RUN_A, ("conveyor", [end("r1", "lost", 0)])],
                 ("conveyor", [end("r1", "lost", 0)]), "is not open", id="step-end-closed-run"),
    pytest.param([BASE, RUN_A], ("conveyor", [end("r1", "fail", 5)]),
                 "is outside the route", id="goto-outside-route"),
    pytest.param([BASE, RUN_A], ("conveyor", [end("r1", "pass", None)]),
                 "only on fail", id="goto-null-on-pass"),
    pytest.param([BASE], ("user", [answer("nope", 1, "yes")]), "unknown ask", id="answer-unknown-ask"),
    pytest.param([BASE, ASK_Q, ("user", [answer("q", 1, "yes")]),
                  ("conveyor", [ask_close("q")])],
                 ("user", [answer("q", 1, "yes")]), "is closed", id="answer-closed-ask"),
    pytest.param([BASE, ASK_Q], ("user", [answer("q", 2, "yes")]),
                 "is not current rev", id="answer-wrong-rev"),
    pytest.param([BASE, ASK_Q], ("user", [answer("q", 1, "maybe")]),
                 "is not allowed", id="answer-kind-mismatch"),
    pytest.param([BASE, ASK_Q], ("user", [answer("q", 1, "change", "")]),
                 "needs a note", id="change-without-note"),
    pytest.param([BASE, ASK_Q], ("conveyor", [answer("q", 1, "yes")]),
                 "only the user", id="answer-by-conveyor"),
    pytest.param([BASE, RUN_A, ("conveyor", [end("r1", "pass", 1)])],
                 ("conveyor", [{"type": "unit_drop", "id": "a", "note": "x"}]),
                 "is done", id="drop-done-unit"),
    pytest.param([BASE, RUN_A], ("conveyor", [{"type": "unit_drop", "id": "a", "note": "x"}]),
                 "open run", id="drop-open-run"),
    pytest.param([BASE, RUN_A], ("orchestrator", [retry("a", None, "x")]),
                 "open run", id="retry-open-run"),
    pytest.param([BASE, RUN_A, ("conveyor", [end("r1", "fail", 0)])],
                 ("orchestrator", [retry("a", 9, "x")]),
                 "is outside the route", id="retry-outside-route"),
    pytest.param([BASE], ("conveyor", [unit("x", ["build"], needs=["unit:ghost"])]),
                 "needs unknown unit ghost", id="needs-unknown-unit"),
    pytest.param([BASE], ("conveyor", [unit("x", ["build"], needs=["ask:ghost"])]),
                 "needs unknown ask ghost", id="needs-unknown-ask"),
    pytest.param([BASE], ("conveyor", [unit("x", ["build"], needs=["unit:y"]),
                                       unit("y", ["build"], needs=["unit:x"])]),
                 "form a cycle", id="needs-cycle"),
    pytest.param([("conveyor", [goal(), unit("h", ["ship"])])],
                 ("conveyor", [start("r1", "h", 0, "ship", pid=None, pid_start=None)]),
                 "has no answered ask", id="human-step-without-answer"),
    pytest.param([BASE], ("conveyor", [start("r1", "a", 0, "build", pid=None)]),
                 "needs a pid", id="agent-step-without-pid"),
    pytest.param([BASE], ("conveyor", [{"type": "goal", "id": "g2", "title": "t",
                                        "priority": 1, "seq": 9}]),
                 "set by append", id="caller-sets-seq"),
    pytest.param([BASE], ("conveyor", [{"type": "goal", "id": "g2", "title": "t",
                                        "priority": 1, "color": "red"}]),
                 "unknown field color", id="unknown-field"),
    pytest.param([BASE], ("conveyor", [{"type": "goal", "id": "g2"}]),
                 "misses title", id="missing-field"),
    pytest.param([BASE], ("conveyor", [goal("g2"), {"type": "goal", "id": "g3"}]),
                 "misses title", id="batch-second-event-bad"),
    pytest.param([BASE], ("conveyor", [{"type": "station", "id": "nope", "paused": True,
                                        "reason": "x"}]),
                 "unknown station", id="station-unknown"),
    pytest.param([BASE], ("conveyor", [ask_event("q2", uid="ghost")]),
                 "unknown unit ghost", id="ask-unknown-unit"),
    pytest.param([BASE], ("conveyor", [ask_close("nope")]), "unknown ask nope",
                 id="ask-close-unknown"),
    pytest.param([BASE], ("conveyor", [ask_event("c", kind="choice")]), "needs options",
                 id="choice-without-options"),
    pytest.param([BASE, RUN_A], ("user", [end("r1", "lost", 0)]), "only the conveyor writes",
                 id="user-writes-step-end"),
    pytest.param([BASE], ("orchestrator", [start("r1", "a", 0, "build")]),
                 "only the conveyor writes", id="orchestrator-writes-step-start"),
    pytest.param([BASE], ("cli", [progress("r1")]), "only the conveyor writes",
                 id="cli-writes-progress"),
    pytest.param([BASE], ("conveyor", [goal("g2\n")]), "bad format",
                 id="id-ends-in-newline"),
    pytest.param([BASE], ("conveyor", [unit("u2\n")]), "bad format",
                 id="unit-id-ends-in-newline"),
    pytest.param([BASE], ("cli", [ask_event("q2\n")]), "bad format",
                 id="ask-id-ends-in-newline"),
    pytest.param([BASE], ("conveyor", [unit("u3", needs=["unit:g1\n"])]), "bad format",
                 id="need-id-ends-in-newline"),
    pytest.param([BASE], ("conveyor", [unit("u4", route=["build\n"])]), "bad format",
                 id="route-id-ends-in-newline"),
]


@pytest.mark.parametrize("setup, bad, message", CASES)
def test_refused_append_writes_nothing(root, setup, bad, message):
    for by, events in setup:
        add(root, events, by)
    before = ledger_bytes(root)
    with pytest.raises(LedgerError, match=message):
        add(root, bad[1], bad[0])
    assert ledger_bytes(root) == before


def test_schema_has_a_def_for_every_event_type():
    defs = ledger._schema()["$defs"]
    assert all(kind in defs for kind in ledger.EVENT_TYPES)


def test_unknown_by_is_refused(root):
    with pytest.raises(LedgerError, match="unknown by"):
        add(root, [goal()], "robot")


def test_batch_is_all_or_nothing(root):
    add(root, [goal()])
    before = ledger_bytes(root)
    with pytest.raises(LedgerError):
        add(root, [goal("g2"), unit("x", ["nope"])])
    assert ledger_bytes(root) == before
    assert [g["id"] for g in ledger.load(root)["goals"]] == ["g1"]


def test_each_event_type_is_written_and_replayed(root):
    add(root, [goal(), unit("a", ["build"]), unit("b", ["build"]), unit("c"), ask_event("q")])
    add(root, [start("r1", "a", 0, "build"), progress("r1", 1, 2, "half"), end("r1", "pass", 1)])
    add(root, [{"type": "station", "id": "build", "paused": True, "reason": "maint"}])
    add(root, [answer("q", 1, "yes")], by="user")
    add(root, [ask_close("q")])
    add(root, [{"type": "unit_drop", "id": "b", "note": "not needed"}])
    add(root, [retry("a", 0, "redo")], by="orchestrator")
    add(root, [{"type": "review", "seq_seen": 7, "summary": "fine", "cost_usd": 0.0}])
    state = ledger.load(root)
    assert state["error"] is None
    assert state["seq"] == 14
    units = {u["id"]: u for u in state["units"]}
    assert units["a"]["state"] == "ready"
    assert units["a"]["rescues"] == 1 and units["a"]["goto_note"] == "redo"
    assert units["b"]["state"] == "dropped"
    assert units["c"]["route"] == ["plan", "build", "ship"]
    assert state["goals"] == [{"id": "g1", "title": "Goal g1", "priority": 1,
                               "units": 2, "units_done": 0}]
    assert state["stations"] == {"build": {"paused": True, "reason": "maint", "by": "conveyor"}}
    assert state["asks"][0]["state"] == "closed" and state["asks"][0]["answer"] == "yes"
    assert [d["answer"] for d in state["decisions"]] == ["yes"]
    assert state["runs"][0]["result"] == "pass" and state["runs"][0]["done"] == 1
    assert len(state["reviews"]) == 1 and state["cost_today"] == 0.0


def test_unit_state_follows_first_matching_rule(root):
    add(root, [goal(), ask_event("ok"),
               unit("d1", ["build"]), unit("dr", ["build"]), unit("w", ["build"]),
               unit("s", ["build"]), unit("rd", ["build"]),
               unit("bl", ["build"], needs=["unit:w"]),
               unit("h", ["build"], needs=["ask:ok"]),
               unit("h2", ["build"], needs=["ask:ok", "unit:w"]),
               unit("hu", ["ship"])])
    add(root, [start("r1", "d1", 0, "build"), end("r1", "pass", 1)])
    add(root, [{"type": "unit_drop", "id": "dr", "note": "no"}])
    add(root, [start("rw", "w", 0, "build")])
    add(root, [start("rs", "s", 0, "build"), end("rs", "fail", None, "broke")])
    add(root, [unit("s", needs=["unit:w"])])
    add(root, [unit("dr", needs=["unit:w"])])
    states = {u["id"]: u["state"] for u in ledger.load(root)["units"]}
    assert states == {"d1": "done", "dr": "dropped", "w": "working", "s": "stopped",
                      "rd": "ready", "bl": "blocked", "h": "needs_human",
                      "h2": "needs_human", "hu": "needs_human"}


def test_needs_may_name_a_unit_created_later_in_the_same_batch(root):
    add(root, [goal(), unit("x", ["build"], needs=["unit:y"]), unit("y", ["build"])])
    states = {u["id"]: u["state"] for u in ledger.load(root)["units"]}
    assert states == {"x": "blocked", "y": "ready"}


def test_unit_without_route_takes_default_route(root):
    add(root, [goal(), unit("d")])
    assert unit_state(root, "d")["route"] == ["plan", "build", "ship"]


def test_attempt_goto_stopped_and_lost_rules(root):
    add(root, [goal(), unit("x", ["plan", "build"])])
    add(root, [start("r1", "x", 0, "plan", pid=10), end("r1", "fail", 0, "bad", FAILED_CHECK)])
    state = unit_state(root, "x")
    assert state["attempt"] == 2 and state["step"] == 0 and state["state"] == "ready"
    assert state["last_fail"]["station"] == "plan"
    assert state["last_fail"]["note"] == "bad" and len(state["last_fail"]["checks"]) == 1
    add(root, [start("r2", "x", 0, "plan", attempt=2, pid=11), end("r2", "lost", 0, "gone")])
    assert unit_state(root, "x")["attempt"] == 2
    add(root, [start("r3", "x", 0, "plan", attempt=2, pid=12), end("r3", "pass", 1)])
    state = unit_state(root, "x")
    assert state["step"] == 1 and state["attempt"] == 1 and state["last_fail"] is None
    add(root, [start("r4", "x", 1, "build", pid=13), end("r4", "fail", None, "out")])
    state = unit_state(root, "x")
    assert state["state"] == "stopped" and state["step"] == 1
    assert state["stopped_reason"] == "out"
    add(root, [retry("x", None, "again")], by="orchestrator")
    state = unit_state(root, "x")
    assert state["state"] == "ready" and state["step"] == 1
    assert state["rescues"] == 1 and state["goto_note"] == "again" and state["attempt"] == 1
    add(root, [retry("x", 0, "again2")], by="orchestrator")
    state = unit_state(root, "x")
    assert state["rescues"] == 2 and state["step"] == 0
    add(root, [retry("x", None, "manual")], by="cli")
    state = unit_state(root, "x")
    assert state["rescues"] == 0 and state["step"] == 0
    add(root, [start("r5", "x", 0, "plan", pid=14), end("r5", "pass", 1),
               start("r6", "x", 1, "build", pid=15), end("r6", "pass", 2)])
    state = unit_state(root, "x")
    assert state["state"] == "done" and state["progress"] == 1.0
    assert state["finished_at"] is not None


def test_human_step_batch_for_change_then_yes(root):
    add(root, [goal(), unit("h", ["plan", "ship"])])
    add(root, [start("r1", "h", 0, "plan", pid=3), end("r1", "pass", 1)])
    state = unit_state(root, "h")
    assert state["state"] == "needs_human" and state["waiting_on"] == ["ask:h-ship"]
    add(root, [ask_event("h-ship", uid="h")])
    assert unit_state(root, "h")["state"] == "needs_human"
    add(root, [answer("h-ship", 1, "change", "redo it")], by="user")
    assert unit_state(root, "h")["state"] == "ready"
    add(root, [start("r2", "h", 1, "ship", pid=None, pid_start=None),
               end("r2", "fail", 0, "redo it"), ask_close("h-ship", "change")])
    state = unit_state(root, "h")
    assert state["step"] == 0 and state["goto_note"] == "redo it"
    assert state["attempt"] == 1 and state["state"] == "ready"
    add(root, [start("r3", "h", 0, "plan", pid=4), end("r3", "pass", 1)])
    add(root, [ask_event("h-ship", uid="h")])
    assert unit_state(root, "h")["state"] == "needs_human"
    add(root, [answer("h-ship", 2, "yes")], by="user")
    add(root, [start("r4", "h", 1, "ship", pid=None, pid_start=None),
               end("r4", "pass", 2), ask_close("h-ship", "yes")])
    assert unit_state(root, "h")["state"] == "done"
    assert [d["answer"] for d in ledger.load(root)["decisions"]] == ["yes", "change"]


def test_answer_changes_until_close_and_new_revision_drops_it(root):
    add(root, [goal(), ask_event("q")])
    add(root, [answer("q", 1, "yes")], by="user")
    add(root, [answer("q", 1, "change", "why")], by="user")
    state = ledger.load(root)
    assert state["asks"][0]["answer"] == "change" and state["asks"][0]["state"] == "answered"
    add(root, [ask_event("q")])
    state = ledger.load(root)
    ask = state["asks"][0]
    assert ask["rev"] == 2 and ask["answer"] is None and ask["state"] == "open"
    assert [d["answer"] for d in state["decisions"]] == ["change", "yes"]


def test_progress_values(root):
    add(root, [goal(), unit("p", ["plan", "build"])])
    add(root, [start("r1", "p", 0, "plan", pid=5), progress("r1", 1, 4, "")])
    assert unit_state(root, "p")["progress"] == pytest.approx(0.125)
    add(root, [progress("r1", 9, 4, "")])
    assert unit_state(root, "p")["progress"] == pytest.approx(0.5)
    add(root, [end("r1", "pass", 1)])
    assert unit_state(root, "p")["progress"] == pytest.approx(0.5)
    add(root, [start("r2", "p", 1, "build", pid=6), progress("r2", 0, 0, "")])
    assert unit_state(root, "p")["progress"] == pytest.approx(0.5)
    add(root, [end("r2", "pass", 2)])
    assert unit_state(root, "p")["progress"] == 1.0


def test_cost_today_counts_today_only(root):
    add(root, [goal(), unit("c", ["build"])])
    add(root, [start("r1", "c", 0, "build", pid=8), end("r1", "pass", 1, cost=0.5)])
    add(root, [{"type": "review", "seq_seen": 0, "summary": "s", "cost_usd": 0.25}])
    assert ledger.load(root)["cost_today"] == pytest.approx(0.75)
    old = {"v": 1, "seq": ledger.load(root)["seq"] + 1, "ts": "2001-01-01T00:00:00Z",
           "by": "cli", "type": "review", "seq_seen": 0, "summary": "old", "cost_usd": 10.0}
    with open(ledger.ledger_file(root), "a", encoding="utf-8") as handle:
        handle.write(json.dumps(old) + "\n")
    state = ledger.load(root)
    assert state["cost_today"] == pytest.approx(0.75)
    assert len(state["reviews"]) == 2


def test_torn_last_line_blocks_appends(root):
    add(root, [goal()])
    path = ledger.ledger_file(root)
    with open(path, "ab") as handle:
        handle.write(b'{"v":1,"seq":2,"ts":')
    before = path.read_bytes()
    state = ledger.load(root)
    assert state["error"].startswith("line 2")
    assert [g["id"] for g in state["goals"]] == ["g1"]
    with pytest.raises(LedgerError, match="fix it before appending"):
        add(root, [goal("g2")])
    assert path.read_bytes() == before


def test_bad_middle_line_is_named_and_later_lines_still_replay(root):
    path = ledger.ledger_file(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(envelope(1, goal("g1"))), "not json", json.dumps(envelope(3, goal("g3")))]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    state = ledger.load(root)
    assert state["error"].startswith("line 2: ")
    assert [g["id"] for g in state["goals"]] == ["g1", "g3"]


def test_load_never_raises_for_file_content(root):
    path = ledger.ledger_file(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xfe\x00\n[]\n{\"v\":1}\n")
    state = ledger.load(root)
    assert state["error"].startswith("line 1: ")
    assert state["units"] == [] and state["goals"] == []


def _worker(root, wid):
    """Append 50 review events one at a time from a separate process."""
    for index in range(50):
        event = {"type": "review", "seq_seen": 0, "summary": f"{wid}-{index}", "cost_usd": 0.0}
        ledger.append(root, [event], "conveyor")  # only the conveyor writes reviews


def test_eight_processes_append_whole_lines(root):
    ctx = multiprocessing.get_context("fork")
    procs = [ctx.Process(target=_worker, args=(str(root), wid)) for wid in range(8)]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(60)
    assert all(proc.exitcode == 0 for proc in procs)
    lines = ledger_bytes(root).split(b"\n")
    assert lines[-1] == b""
    records = [json.loads(line) for line in lines[:-1]]
    assert len(records) == 400
    assert [record["seq"] for record in records] == list(range(1, 401))
    state = ledger.load(root)
    assert state["error"] is None and len(state["reviews"]) == 400


def test_wait_returns_new_events_and_times_out(root):
    add(root, [goal()])
    assert ledger.wait(root, 0, None, 0.0)[0]["type"] == "goal"
    assert ledger.wait(root, 1, None, 0.2) == []
    review = {"type": "review", "seq_seen": 0, "summary": "later", "cost_usd": 0.0}
    timer = threading.Timer(0.3, add, args=(root, [review], "conveyor"))
    timer.start()
    found = ledger.wait(root, 1, ["review"], 5)
    timer.join()
    assert [event["type"] for event in found] == ["review"]
    assert found[0]["seq"] == 2


def test_twenty_thousand_events_load_under_three_seconds(root):
    add(root, [goal()])
    stamp = "2026-12-26T10:00:00Z"
    lines = [json.dumps({"v": 1, "seq": seq, "ts": stamp, "by": "cli", "type": "review",
                         "seq_seen": 0, "summary": "r", "cost_usd": 0.0})
             for seq in range(2, 20001)]
    with open(ledger.ledger_file(root), "a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    started = time.perf_counter()
    state = ledger.load(root)
    elapsed = time.perf_counter() - started
    print(f"\nload of 20000 events: {elapsed:.3f} s")
    assert state["error"] is None and state["seq"] == 20000
    assert len(state["reviews"]) == 19999
    assert elapsed < 3.0, f"load took {elapsed:.2f} s"


def ask_state(root, aid):
    """The state of one ask in the view: open, answered or closed."""
    return next(a["state"] for a in ledger.load(root)["asks"] if a["id"] == aid)


def test_ask_close_needs_an_answer_unless_nothing_waits_on_it(root):
    add(root, [goal(), unit("a", ["build"], needs=["ask:q"]), ask_event("q"), ask_event("r")])
    with pytest.raises(LedgerError, match="has no answer"):
        add(root, [ask_close("q")], "conveyor")
    add(root, [ask_close("r")], "conveyor")
    assert ask_state(root, "r") == "closed"
    assert ask_state(root, "q") == "open"


def test_stale_human_ask_is_closed_and_refuses_answers_until_a_new_revision(root):
    add(root, [goal(), unit("a", ["build", "ship"])])
    add(root, [start("r1", "a", 0, "build"), end("r1", "pass", 1)])
    add(root, [ask_event("a-ship", uid="a")])
    assert ask_state(root, "a-ship") == "open"
    add(root, [retry("a", 0, "rebuild")], "orchestrator")
    assert ask_state(root, "a-ship") == "closed"
    with pytest.raises(LedgerError, match="is closed"):
        add(root, [answer("a-ship", 1, "yes")], "user")
    add(root, [start("r2", "a", 0, "build"), end("r2", "pass", 1)])
    assert unit_state(root, "a")["state"] == "needs_human"
    with pytest.raises(LedgerError, match="has no answered ask"):
        add(root, [start("r3", "a", 1, "ship", pid=None, pid_start=None)], "conveyor")
    add(root, [ask_event("a-ship", uid="a")])
    add(root, [answer("a-ship", 2, "yes")], "user")
    add(root, [start("r3", "a", 1, "ship", pid=None, pid_start=None)], "conveyor")
    assert unit_state(root, "a")["state"] == "working"


def test_failed_write_cuts_the_batch_back_to_its_old_length(root, monkeypatch):
    add(root, [goal()])
    before = ledger_bytes(root)

    def no_space(fd):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(ledger.os, "fsync", no_space)
    with pytest.raises(OSError):
        add(root, [unit("a", ["build"])])
    monkeypatch.undo()
    assert ledger_bytes(root) == before
    assert ledger.load(root)["error"] is None


@pytest.mark.parametrize("value", ["g\n", "g\nx", "\ng"])
def test_id_rule_refuses_a_newline_anywhere_the_schema_checks_ids(value):
    # ledger matching uses fullmatch, so the schema's ^...$ pattern cannot pass "g\n"
    schema = ledger._schema()
    assert ledger._problem(value, {"$ref": "#/$defs/id"}, schema, "id") == "id has a bad format"
    assert ledger._problem("g", {"$ref": "#/$defs/id"}, schema, "id") is None


@pytest.mark.parametrize("by", ["orchestrator", "cli"])
def test_retry_may_not_name_a_step_past_the_current_one(root, by):
    add(root, [goal(), unit("a", ["plan", "build", "ship"])])
    add(root, [start("r1", "a", 0, "plan"), end("r1", "pass", 1)])
    with pytest.raises(LedgerError, match="is past step 1 of a"):
        add(root, [retry("a", 2, "skip the build")], by)
    assert unit_state(root, "a")["step"] == 1
    add(root, [retry("a", 1, "same step")], by)
    add(root, [retry("a", 0, "back to plan")], by)
    assert unit_state(root, "a")["step"] == 0


def test_route_is_fixed_once_a_unit_waited_at_a_human_step(root):
    add(root, [goal(), unit("h", ["ship", "build"])])
    with pytest.raises(LedgerError, match="is fixed once started"):
        add(root, [unit("h", ["build"])])
    add(root, [ask_event("h-ship", uid="h")])
    with pytest.raises(LedgerError, match="is fixed once started"):
        add(root, [unit("h", ["build"])])
    assert unit_state(root, "h")["route"] == ["ship", "build"]


def test_route_is_fixed_once_a_unit_was_retried_from_step_zero(root):
    add(root, [goal(), unit("r", ["plan", "build"])])
    add(root, [retry("r", 0, "again")], by="cli")
    with pytest.raises(LedgerError, match="is fixed once started"):
        add(root, [unit("r", ["build"])])


def test_route_of_an_untouched_unit_without_a_human_step_may_still_change(root):
    add(root, [goal(), unit("p", ["plan", "build"])])
    add(root, [unit("p", ["build"])])
    assert unit_state(root, "p")["route"] == ["build"]


def test_closing_a_stale_answered_ask_does_not_pass_the_human_step(root):
    add(root, [goal(), unit("a", ["plan", "ship"])])
    add(root, [start("r1", "a", 0, "plan"), end("r1", "pass", 1), ask_event("a-ship", uid="a")])
    add(root, [answer("a-ship", 1, "yes")], by="user")
    add(root, [retry("a", 0, "redo")], by="orchestrator")
    add(root, [start("r2", "a", 0, "plan"), end("r2", "pass", 1)])
    assert unit_state(root, "a")["state"] == "needs_human"
    add(root, [ask_close("a-ship", "stale")])
    assert unit_state(root, "a")["state"] == "needs_human"
    with pytest.raises(LedgerError, match="has no answered ask"):
        add(root, [start("r3", "a", 1, "ship", pid=None, pid_start=None)], "conveyor")


def test_new_ask_revision_clears_the_answer_so_the_human_step_waits_again(root):
    add(root, [goal(), unit("a", ["plan", "ship"])])
    add(root, [start("r1", "a", 0, "plan"), end("r1", "pass", 1), ask_event("a-ship", uid="a")])
    add(root, [answer("a-ship", 1, "yes")], by="user")
    add(root, [ask_event("a-ship", uid="a")])
    assert unit_state(root, "a")["state"] == "needs_human"
    with pytest.raises(LedgerError, match="has no answered ask"):
        add(root, [start("r2", "a", 1, "ship", pid=None, pid_start=None)], "conveyor")


def test_close_is_refused_while_a_human_step_waits_unanswered(root):
    add(root, [goal(), unit("a", ["plan", "ship"])])
    add(root, [start("r1", "a", 0, "plan"), end("r1", "pass", 1), ask_event("a-ship", uid="a")])
    with pytest.raises(LedgerError, match="has no answer"):
        add(root, [ask_close("a-ship")])
    assert unit_state(root, "a")["state"] == "needs_human"


def test_dropped_unit_stays_dropped_when_added_again(root):
    add(root, [goal(), unit("d", ["plan"])])
    add(root, [{"type": "unit_drop", "id": "d", "note": "split"}], by="orchestrator")
    add(root, [unit("d", ["build"])])
    assert unit_state(root, "d")["state"] == "dropped"


def test_answer_to_a_question_closed_normally_says_it_is_closed(root):
    add(root, [ask_event("q")])
    add(root, [ask_close("q")])
    with pytest.raises(LedgerError, match="this question is closed"):
        add(root, [answer("q", 1, "yes")], by="user")


def _choice(aid, uid):
    """A choice ask event for unit uid."""
    return {"type": "ask", "id": aid, "title": "Units?", "question": "Which?", "kind": "choice",
            "options": [{"id": "metric", "label": "Metric"}], "files": [], "unit": uid}


def test_orchestrator_asks_of_an_answered_ask_are_refused_on_append_only(root):
    add(root, [goal(), unit("a", ["build"]), _choice("q", "a")], by="cli")
    add(root, [answer("q", 1, "metric", "use metric units")], by="user")
    with pytest.raises(LedgerError, match="ask q is answered: act on the answer, then close it"):
        add(root, [_choice("q", "a")], by="orchestrator")
    state = ledger.load(root)
    assert state["asks"][0]["state"] == "answered" and state["asks"][0]["answer"] == "metric"
    add(root, [ask_close("q", "retried")], by="orchestrator")
    add(root, [_choice("q", "a")], by="orchestrator")
    assert ledger.load(root)["asks"][0]["state"] == "open"


def test_old_ledger_with_an_orchestrator_reask_still_loads(root):
    add(root, [goal(), unit("a", ["build"]), _choice("q", "a")], by="cli")
    add(root, [answer("q", 1, "metric", "use metric units")], by="user")
    event = dict(_choice("q", "a"), v=1, seq=5, ts="2026-12-27T00:00:00Z", by="orchestrator")
    with open(ledger.ledger_file(root), "ab") as handle:
        handle.write((json.dumps(event, separators=(",", ":")) + "\n").encode("utf-8"))
    state = ledger.load(root)
    assert state["error"] is None and state["seq"] == 5
    assert state["asks"][0]["state"] == "open"


@pytest.fixture
def gate(tmp_path):
    """A factory with build, a human approve station and merge; route build, approve, merge."""
    config = {"stations": {"build": {"kind": "script"}, "approve": {"kind": "human"},
                           "merge": {"kind": "script"}},
              "default_route": ["build", "approve", "merge"]}
    (tmp_path / "factory.json").write_text(json.dumps(config), encoding="utf-8")
    return tmp_path


def waiting(root, uid):
    return unit_state(root, uid)["waiting_on"]


def gate_at_approve(root):
    """Unit a has built and waits at approve; unit b needs a's approval and has not started."""
    add(root, [goal(), unit("a", ["build", "approve", "merge"])])
    add(root, [start("r1", "a", 0, "build"), end("r1", "pass", 1), ask_event("a-approve", uid="a")])
    add(root, [unit("b", ["build"], needs=["ask:a-approve"])])


def approve_yes(root):
    """The user answers yes at approve and the conveyor passes the human step."""
    add(root, [answer("a-approve", 1, "yes")], by="user")
    add(root, [start("r2", "a", 1, "approve", pid=None, pid_start=None), end("r2", "pass", 2),
               ask_close("a-approve")])


def test_b_is_not_held_by_a_passed_approval(gate):
    gate_at_approve(gate)
    assert waiting(gate, "b") == ["ask:a-approve"]
    approve_yes(gate)
    assert waiting(gate, "b") == []
    assert unit_state(gate, "b")["state"] == "ready"


def test_b_is_not_held_once_a_is_done(gate):
    gate_at_approve(gate)
    approve_yes(gate)
    add(gate, [start("r3", "a", 2, "merge"), end("r3", "pass", 3)])
    assert unit_state(gate, "a")["state"] == "done"
    assert waiting(gate, "b") == []
    assert unit_state(gate, "b")["state"] == "ready"


def test_b_is_not_held_after_a_stops_at_merge_and_is_retried_there(gate):
    gate_at_approve(gate)
    approve_yes(gate)
    add(gate, [start("r3", "a", 2, "merge"), end("r3", "fail", None, "boom", checks=FAILED_CHECK)])
    assert unit_state(gate, "a")["state"] == "stopped"
    add(gate, [retry("a", None, "again")], by="orchestrator")
    assert unit_state(gate, "a")["step"] == 2
    assert waiting(gate, "b") == []
    assert unit_state(gate, "b")["state"] == "ready"


def test_merge_fail_sent_back_to_build_makes_the_approval_stale(gate):
    gate_at_approve(gate)
    approve_yes(gate)
    add(gate, [start("r3", "a", 2, "merge"), end("r3", "fail", 0, "again", checks=FAILED_CHECK)])
    assert ask_state(gate, "a-approve") == "closed"
    assert waiting(gate, "b") == ["ask:a-approve"]
    add(gate, [start("r4", "a", 0, "build"), end("r4", "pass", 1)])
    assert waiting(gate, "a") == ["ask:a-approve"]
    assert waiting(gate, "b") == ["ask:a-approve"]
    with pytest.raises(LedgerError, match="has no answered ask"):
        add(gate, [start("r5", "a", 1, "approve", pid=None, pid_start=None)], "conveyor")
    add(gate, [ask_event("a-approve", uid="a")])
    assert waiting(gate, "b") == ["ask:a-approve"]
    add(gate, [answer("a-approve", 2, "yes")], by="user")
    assert waiting(gate, "b") == []


def test_retry_from_build_after_approval_makes_the_approval_stale(gate):
    gate_at_approve(gate)
    approve_yes(gate)
    add(gate, [retry("a", 0, "rebuild")], by="orchestrator")
    assert ask_state(gate, "a-approve") == "closed"
    assert waiting(gate, "b") == ["ask:a-approve"]
    add(gate, [start("r3", "a", 0, "build"), end("r3", "pass", 1)])
    assert waiting(gate, "a") == ["ask:a-approve"]
    add(gate, [ask_event("a-approve", uid="a")])
    assert waiting(gate, "b") == ["ask:a-approve"]
    add(gate, [answer("a-approve", 2, "yes")], by="user")
    assert waiting(gate, "b") == []


def test_change_keeps_b_waiting_until_a_later_yes(gate):
    gate_at_approve(gate)
    add(gate, [answer("a-approve", 1, "change", "redo")], by="user")
    add(gate, [start("r2", "a", 1, "approve", pid=None, pid_start=None),
               end("r2", "fail", 0, "redo"), ask_close("a-approve")])
    assert waiting(gate, "b") == ["ask:a-approve"]
    add(gate, [start("r3", "a", 0, "build"), end("r3", "pass", 1)])
    add(gate, [ask_event("a-approve", uid="a")])
    assert waiting(gate, "b") == ["ask:a-approve"]
    add(gate, [answer("a-approve", 2, "yes")], by="user")
    add(gate, [start("r4", "a", 1, "approve", pid=None, pid_start=None), end("r4", "pass", 2),
               ask_close("a-approve")])
    assert waiting(gate, "b") == []


def test_second_visit_to_the_same_human_station_needs_a_new_answer(tmp_path):
    config = {"stations": {"build": {"kind": "script"}, "approve": {"kind": "human"},
                           "merge": {"kind": "script"}},
              "default_route": ["build"]}
    (tmp_path / "factory.json").write_text(json.dumps(config), encoding="utf-8")
    root = tmp_path
    add(root, [goal(), unit("a", ["build", "approve", "merge", "approve"])])
    add(root, [start("r1", "a", 0, "build"), end("r1", "pass", 1), ask_event("a-approve", uid="a")])
    approve_yes(root)
    add(root, [start("r3", "a", 2, "merge"), end("r3", "pass", 3)])
    assert unit_state(root, "a")["state"] == "needs_human"
    assert waiting(root, "a") == ["ask:a-approve"]
    with pytest.raises(LedgerError, match="has no answered ask"):
        add(root, [start("r4", "a", 3, "approve", pid=None, pid_start=None)], "conveyor")
    with pytest.raises(LedgerError, match="closed"):
        add(root, [answer("a-approve", 1, "yes")], by="user")
    add(root, [ask_event("a-approve", uid="a")])
    add(root, [answer("a-approve", 2, "yes")], by="user")
    add(root, [start("r4", "a", 3, "approve", pid=None, pid_start=None), end("r4", "pass", 4),
               ask_close("a-approve")])
    assert unit_state(root, "a")["state"] == "done"


def test_review_ok_is_stored_and_absent_means_true(root):
    add(root, [goal(), unit("a", ["build"])])
    add(root, [{"type": "review", "seq_seen": 2, "summary": "review failed: boom",
                "cost_usd": 0.0, "ok": False}])
    add(root, [{"type": "review", "seq_seen": 2, "summary": "fine", "cost_usd": 0.0}])
    reviews = ledger.load(root)["reviews"]
    assert [r["ok"] for r in reviews] == [False, True]


def test_old_review_without_ok_loads_as_true(root):
    add(root, [goal()])
    path = ledger.ledger_file(root)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"v": 1, "seq": 2, "ts": "2026-12-01T00:00:00Z", "by": "conveyor",
                                 "type": "review", "seq_seen": 1, "summary": "old",
                                 "cost_usd": 0.0}) + "\n")
    state = ledger.load(root)
    assert state["error"] is None
    assert state["reviews"][0]["ok"] is True


@pytest.mark.parametrize("bad", ["yes", 1, None, "false"])
def test_non_boolean_review_ok_is_refused(root, bad):
    add(root, [goal()])
    before = ledger_bytes(root)
    with pytest.raises(LedgerError):
        add(root, [{"type": "review", "seq_seen": 0, "summary": "x", "cost_usd": 0.0, "ok": bad}])
    assert ledger_bytes(root) == before
