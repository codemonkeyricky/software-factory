"""Tests for the conveyor and the factory command line. Scripts only, no network, no model."""

import fcntl
import http.client
import io
import json
import os
import signal
import socketserver
import subprocess
import sys
import threading
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from factory import attention, cli, conveyor, gitwork, ledger
from factory.server import make_server

REPO = Path(__file__).resolve().parents[1]
PY = sys.executable

SLOW = (
    "import os, pathlib, sys, time\n"
    "p = pathlib.Path(os.environ['FACTORY_ROOT'], 'phase')\n"
    "if p.exists():\n"
    "    sys.exit(0)\n"
    "p.touch()\n"
    "time.sleep(60)\n"
)
LINT = (
    "import os, pathlib, sys\n"
    "p = pathlib.Path(os.environ['FACTORY_ROOT'], 'lint-ok')\n"
    "if p.exists():\n"
    "    sys.exit(0)\n"
    "p.touch()\n"
    "sys.exit(1)\n"
)
FLAKY = (
    "import os, pathlib, sys\n"
    "p = pathlib.Path(os.environ['FACTORY_ROOT'], 'flaky-ok')\n"
    "sys.exit(0 if p.exists() else 1)\n"
)
WRITE = (
    "import os, pathlib\n"
    "name = os.environ['FACTORY_UNIT']\n"
    "pathlib.Path(name + '.txt').write_text('done\\n')\n"
    "if name == 'bad':\n"
    "    pathlib.Path('BREAK').write_text('x\\n')\n"
)
GUARD = "import os, sys\nsys.exit(1 if os.path.exists('BREAK') else 0)\n"
REVIEW = (
    "import os, sys\n"
    "sys.stdin.read()\n"
    "print('REVIEW: actor ' + os.environ.get('FACTORY_ACTOR', ''))\n"
)
FAIL = "import sys; sys.exit(1)"
PASS = "pass"


def py(code):
    """An argv that runs code with this interpreter."""
    return [PY, "-c", code]


def make_root(tmp_path, stations, route, git=None, review=None, budget=None, stop_after=3):
    """A factory root with a goal, agents/write.md and a factory.json."""
    root = tmp_path / "factory"
    (root / "agents").mkdir(parents=True)
    (root / "agents" / "write.md").write_text("Do the work.\n", encoding="utf-8")
    config = {
        "name": "test", "port": 8990, "stations": stations, "default_route": route,
        "budget": budget or {"run_usd": 1, "day_usd": 10},
        "review": review or {"every_s": 1200, "command": []},
        "station_stop_after": stop_after, "git": git,
    }
    (root / "factory.json").write_text(json.dumps(config), encoding="utf-8")
    ledger.append(str(root), [{"type": "goal", "id": "g", "title": "Goal", "priority": 0}],
                  by="cli")
    return str(root)


def add_unit(root, uid, route=None):
    """Add a unit under goal g, on the default route unless one is given."""
    event = {"type": "unit", "id": uid, "goal": "g", "title": f"Unit {uid}"}
    if route is not None:
        event["route"] = route
    ledger.append(root, [event], by="cli")


def read_events(root):
    """Every event of the ledger, in order."""
    text = Path(root, "ledger", "ledger.jsonl").read_text(encoding="utf-8")
    events = []
    for line in text.splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:
            continue  # the ledger error test writes a bad line on purpose
    return events


def of_type(root, kind, unit=None):
    """Events of one type, optionally only those of one unit (via their run ids)."""
    events = read_events(root)
    if unit is None:
        return [e for e in events if e["type"] == kind]
    runs = {e["run"] for e in events if e["type"] == "step_start" and e["unit"] == unit}
    if kind == "step_start":
        return [e for e in events if e["type"] == kind and e["unit"] == unit]
    return [e for e in events if e["type"] == kind and e.get("run") in runs]


def unit_of(root, uid):
    """The derived view of one unit."""
    return next(u for u in ledger.load(root)["units"] if u["id"] == uid)


def run_idle(root):
    """Run the line until nothing is ready, running or due; must exit 0."""
    assert conveyor.Conveyor(root).run(until_idle=True) == 0


def run_in_thread(root):
    """Start the line in a thread and return (conveyor, thread); stop it with stopping = True."""
    line = conveyor.Conveyor(root)
    thread = threading.Thread(target=line.run, daemon=True)
    thread.start()
    return line, thread


def wait_for(predicate, timeout):
    """Poll predicate until it is true or timeout seconds pass; return its last value."""
    end = time.monotonic() + timeout
    value = predicate()
    while not value and time.monotonic() < end:
        time.sleep(0.05)
        value = predicate()
    return value


def _alive(pid):
    """True when the process exists and is not a zombie."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return text.rsplit(")", 1)[1].split()[0] not in ("Z", "X")


def git(path, *args):
    """Run git in path and return its stdout."""
    done = subprocess.run(["git", "-C", str(path), *args], check=True,
                          capture_output=True, text=True)
    return done.stdout.strip()


def git_repo(path):
    """A git repository on branch main with one commit."""
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    (path / "README.md").write_text("base\n", encoding="utf-8")
    git(path, "add", "README.md")
    git(path, "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm", "base")


def test_line_goes_on_while_one_waits_and_one_fails(tmp_path):
    stations = {"build": {"kind": "script", "command": py(PASS)},
                "review": {"kind": "human"},
                "broken": {"kind": "script", "command": py(FAIL)}}
    root = make_root(tmp_path, stations, ["review"])
    add_unit(root, "a", ["review"])
    add_unit(root, "b", ["build"])
    add_unit(root, "c", ["broken"])
    run_idle(root)
    assert unit_of(root, "b")["state"] == "done"
    assert unit_of(root, "a")["state"] == "needs_human"
    assert unit_of(root, "c")["state"] == "stopped"


def test_answer_starts_unit_within_three_seconds(tmp_path):
    stations = {"review": {"kind": "human"}}
    root = make_root(tmp_path, stations, ["review"])
    add_unit(root, "a", ["review"])
    run_idle(root)
    assert unit_of(root, "a")["state"] == "needs_human"
    line, thread = run_in_thread(root)
    ledger.append(root, [{"type": "answer", "ask": "a-review", "rev": 1, "answer": "yes",
                          "note": ""}], by="user")
    started = time.monotonic()
    done = wait_for(lambda: unit_of(root, "a")["state"] == "done", 3.0)
    line.stopping = True
    thread.join(10)
    assert done, "the unit did not finish within 3 s of the answer"
    assert time.monotonic() - started < 3.0


def test_change_goes_back_with_note_and_rearrival_needs_a_new_answer(tmp_path):
    stations = {"build": {"kind": "script", "command": py(PASS)},
                "review": {"kind": "human"}}
    root = make_root(tmp_path, stations, ["build", "review"])
    add_unit(root, "a")
    run_idle(root)
    assert unit_of(root, "a")["state"] == "needs_human"
    ledger.append(root, [{"type": "answer", "ask": "a-review", "rev": 1, "answer": "change",
                          "note": "fix it"}], by="user")
    run_idle(root)
    change = [e for e in of_type(root, "step_end", "a") if e["note"] == "fix it"]
    assert change and change[0]["result"] == "fail" and change[0]["goto"] == 0
    after = unit_of(root, "a")
    assert after["state"] == "needs_human" and after["step"] == 1
    ask = next(a for a in ledger.load(root)["asks"] if a["id"] == "a-review")
    assert ask["rev"] == 2 and ask["state"] == "open"
    run_idle(root)
    assert unit_of(root, "a")["state"] == "needs_human"
    ledger.append(root, [{"type": "answer", "ask": "a-review", "rev": 2, "answer": "yes",
                          "note": ""}], by="user")
    run_idle(root)
    assert unit_of(root, "a")["state"] == "done"


def test_on_fail_sends_the_unit_back_to_its_index(tmp_path):
    stations = {"build": {"kind": "script", "command": py(PASS)},
                "lint": {"kind": "script", "command": py(LINT), "on_fail": "build"}}
    root = make_root(tmp_path, stations, ["build", "lint"])
    add_unit(root, "a")
    run_idle(root)
    assert unit_of(root, "a")["state"] == "done"
    ends = of_type(root, "step_end", "a")
    assert [(e["result"], e["goto"]) for e in ends] == [
        ("pass", 1), ("fail", 0), ("pass", 1), ("pass", 2)]


def test_retries_then_stopped_then_retry_finishes(tmp_path):
    stations = {"flaky": {"kind": "script", "command": py(FLAKY)}}
    root = make_root(tmp_path, stations, ["flaky"])
    add_unit(root, "a")
    run_idle(root)
    assert unit_of(root, "a")["state"] == "stopped"
    assert len(of_type(root, "step_end", "a")) == 2
    Path(root, "flaky-ok").touch()
    ledger.append(root, [{"type": "unit_retry", "id": "a", "note": "try again",
                          "from_step": None}], by="cli")
    run_idle(root)
    assert unit_of(root, "a")["state"] == "done"


def test_line_stop_pauses_after_three_units_and_others_go_on(tmp_path):
    stations = {"flaky": {"kind": "script", "command": py(FAIL)},
                "ok": {"kind": "script", "command": py(PASS)}}
    root = make_root(tmp_path, stations, ["flaky"], stop_after=3)
    for uid in ("f1", "f2", "f3", "f4"):
        add_unit(root, uid, ["flaky"])
    add_unit(root, "o", ["ok"])
    run_idle(root)
    paused = ledger.load(root)["stations"]["flaky"]
    assert paused["paused"] is True and "3 units failed" in paused["reason"]
    assert unit_of(root, "o")["state"] == "done"
    assert unit_of(root, "f4")["state"] == "ready"
    assert len(of_type(root, "step_start", "f1")) + len(of_type(root, "step_start", "f2")) \
        + len(of_type(root, "step_start", "f3")) + len(of_type(root, "step_start", "f4")) == 5


def test_kill9_mid_step_then_restart_gives_one_lost_and_no_orphan(tmp_path):
    root = make_root(tmp_path, {"slow": {"kind": "script", "command": py(SLOW)}}, ["slow"])
    add_unit(root, "a")
    code = "import sys; from factory import conveyor; sys.exit(conveyor.Conveyor(sys.argv[1]).run())"
    proc = subprocess.Popen([PY, "-c", code, root], cwd=REPO)
    try:
        started = wait_for(lambda: of_type(root, "step_start", "a"), 10)
        assert started, "the step never started"
        child = started[0]["pid"]
        assert wait_for(lambda: Path(root, "phase").exists(), 10)
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(10)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert _alive(child)
    run_idle(root)
    ends = of_type(root, "step_end", "a")
    assert [e["result"] for e in ends] == ["lost", "pass"]
    assert ends[0]["note"] == "conveyor restarted"
    assert unit_of(root, "a")["state"] == "done"
    assert wait_for(lambda: not _alive(child), 5), "the step's process group is still alive"


def test_second_conveyor_exits_two(tmp_path, capsys):
    root = make_root(tmp_path, {}, [])
    holder = conveyor.Conveyor(root)._lock()
    try:
        assert holder is not None
        assert conveyor.Conveyor(root).run(until_idle=True) == 2
    finally:
        holder.close()
    assert "already running" in capsys.readouterr().err


def test_sigterm_stops_running_steps_as_lost(tmp_path):
    root = make_root(tmp_path, {"slow": {"kind": "script", "command": py(SLOW)}}, ["slow"])
    add_unit(root, "a")
    code = "import sys; from factory import conveyor; sys.exit(conveyor.Conveyor(sys.argv[1]).run())"
    proc = subprocess.Popen([PY, "-c", code, root], cwd=REPO)
    try:
        started = wait_for(lambda: of_type(root, "step_start", "a"), 10)
        assert started, "the step never started"
        child = started[0]["pid"]
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(15) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
    ends = of_type(root, "step_end", "a")
    assert [e["result"] for e in ends] == ["lost"]
    assert wait_for(lambda: not _alive(child), 5), "the step's process group is still alive"


def test_git_merge_keeps_good_units_and_leaves_sha_when_check_breaks(tmp_path):
    root_path = tmp_path / "factory"
    git_repo(root_path)
    stations = {
        "write": {"kind": "agent", "command": py(WRITE), "prompt": "agents/write.md",
                  "must_change": True},
        "merge": {"kind": "script", "builtin": "merge",
                  "checks": [{"name": "guard", "command": py(GUARD)}]},
    }
    root = make_root(tmp_path, stations, ["write", "merge"],
                     git={"base": "main", "integration": "integration"})
    git(root_path, "add", "factory.json", "agents")
    git(root_path, "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm",
        "config")
    add_unit(root, "good")
    run_idle(root)
    assert unit_of(root, "good")["state"] == "done"
    before = git(root_path, "rev-parse", "integration")
    assert git(root_path, "show", "integration:good.txt") == "done"
    add_unit(root, "bad")
    run_idle(root)
    assert unit_of(root, "bad")["state"] == "stopped"
    assert git(root_path, "rev-parse", "integration") == before
    assert "bad.txt" not in git(root_path, "ls-tree", "--name-only", "integration").split()


def test_must_change_fails_a_step_that_changes_nothing(tmp_path):
    root_path = tmp_path / "factory"
    git_repo(root_path)
    stations = {"write": {"kind": "agent", "command": py(PASS), "prompt": "agents/write.md",
                          "must_change": True}}
    root = make_root(tmp_path, stations, ["write"], git={"base": "main", "integration": "integration"})
    add_unit(root, "idle")
    run_idle(root)
    ends = of_type(root, "step_end", "idle")
    assert ends and ends[0]["result"] == "fail"
    assert "no change" in ends[0]["note"]


def test_refresh_is_skipped_when_uncommitted_work_is_left(tmp_path):
    root_path = tmp_path / "factory"
    git_repo(root_path)
    root = make_root(tmp_path, {"write": {"kind": "agent", "command": py(PASS),
                                           "prompt": "agents/write.md"}}, ["write"],
                     git={"base": "main", "integration": "integration"})
    path = gitwork.ensure(root, "a")
    Path(path, "scratch.txt").write_text("kept\n", encoding="utf-8")
    conveyor.Conveyor(root)._prepare({"unit": "a", "run": "r1", "commit": False}, {"kind": "agent"})
    assert Path(path, "scratch.txt").read_text(encoding="utf-8") == "kept\n"


def test_missing_command_records_a_start_and_end_pair(tmp_path):
    stations = {"missing": {"kind": "script", "command": ["no-such-program-for-h"]}}
    root = make_root(tmp_path, stations, ["missing"])
    add_unit(root, "a")
    run_idle(root)
    assert unit_of(root, "a")["state"] == "stopped"
    starts = of_type(root, "step_start", "a")
    ends = of_type(root, "step_end", "a")
    assert len(starts) == len(ends) == 2
    assert all(e["result"] == "fail" for e in ends)


def test_review_runs_when_a_unit_stops_and_not_again_without_change(tmp_path):
    stations = {"bad": {"kind": "script", "command": py(FAIL)}}
    review = {"every_s": 1200, "command": py(REVIEW)}
    root = make_root(tmp_path, stations, ["bad"], review=review)
    add_unit(root, "a")
    run_idle(root)
    reviews = of_type(root, "review")
    assert len(reviews) == 1
    assert reviews[0]["summary"] == "actor orchestrator"
    run_idle(root)
    assert len(of_type(root, "review")) == 1


def test_budget_used_up_starts_nothing_for_agents(tmp_path):
    stations = {"build": {"kind": "agent", "command": py(PASS), "prompt": "agents/write.md"}}
    root = make_root(tmp_path, stations, ["build"], budget={"run_usd": 1, "day_usd": 0})
    add_unit(root, "a")
    run_idle(root)
    assert unit_of(root, "a")["state"] == "ready"
    assert of_type(root, "step_start") == []


def test_ledger_error_stops_starts_until_fixed(tmp_path, capsys):
    stations = {"build": {"kind": "script", "command": py(PASS)}}
    root = make_root(tmp_path, stations, ["build"])
    add_unit(root, "a")
    ledger_path = Path(root, "ledger", "ledger.jsonl")
    good = ledger_path.read_text(encoding="utf-8")
    ledger_path.write_text(good + "not json\n", encoding="utf-8")
    line, thread = run_in_thread(root)
    try:
        time.sleep(1.5)
        assert of_type(root, "step_start", "a") == []
        ledger_path.write_text(good, encoding="utf-8")
        finished = wait_for(lambda: unit_of(root, "a")["state"] == "done", 6)
    finally:
        line.stopping = True
        thread.join(10)
    assert finished
    assert capsys.readouterr().out.count("ledger error") == 1


def _run_cli(*args):
    """Run the command line in-process; return (exit code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(list(args))
    return code, out.getvalue(), err.getvalue()


def test_each_cli_command_runs_once(tmp_path, monkeypatch):
    base = tmp_path / "new"
    code, out, _ = _run_cli("init", str(base))
    assert code == 0 and (base / "factory.json").exists()
    assert _run_cli("init", str(base))[0] == 1
    root = str(base)
    config = {"name": "new", "port": 8990, "stations": {"build": {"kind": "script",
                                                                  "command": py(PASS)}},
              "default_route": ["build"], "budget": {"run_usd": 1, "day_usd": 10},
              "review": {"every_s": 1200, "command": []}, "station_stop_after": 3, "git": None}
    (base / "factory.json").write_text(json.dumps(config), encoding="utf-8")
    assert _run_cli("--root", root, "check")[:2] == (0, "OK\n")
    goal_file = tmp_path / "add.json"
    goal_file.write_text(json.dumps([
        {"type": "goal", "id": "g", "title": "Goal", "priority": 0},
        {"type": "unit", "id": "a", "goal": "g", "title": "A"},
        {"type": "unit", "id": "b", "goal": "g", "title": "B"},
    ]), encoding="utf-8")
    assert _run_cli("--root", root, "add", str(goal_file))[0] == 0
    answer_file = tmp_path / "answer.json"
    answer_file.write_text(json.dumps({"type": "answer", "ask": "q", "rev": 1,
                                       "answer": "yes", "note": ""}), encoding="utf-8")
    code, _, err = _run_cli("--root", root, "add", str(answer_file))
    assert code == 1 and "answers are given on the page" in err
    ask_file = tmp_path / "ask.json"
    ask_file.write_text(json.dumps({"id": "q", "title": "Q", "question": "Ready?",
                                    "kind": "approve"}), encoding="utf-8")
    assert _run_cli("--root", root, "ask", str(ask_file))[0] == 0
    assert _run_cli("--root", root, "status")[0] == 0
    code, out, _ = _run_cli("--root", root, "status", "--json")
    assert code == 0 and json.loads(out)["units"] == 2
    assert _run_cli("--root", root, "next")[0] == 0
    assert _run_cli("--root", root, "pause", "build", "--reason", "test")[0] == 0
    assert _run_cli("--root", root, "resume", "build")[0] == 0
    assert _run_cli("--root", root, "close", "q", "--outcome", "done")[0] == 0
    assert _run_cli("--root", root, "drop", "b", "--note", "not needed")[0] == 0
    assert _run_cli("--root", root, "retry", "a", "--note", "again")[0] == 0
    assert _run_cli("--root", root, "wait", "--timeout", "0.2")[0] == 3
    assert _run_cli("--root", root, "run", "--once")[0] == 0
    # serve and kaizen run through the real modules. Port 0 binds a free port,
    # and serve_forever returns at once so serve binds and stops right away.
    config["port"] = 0
    (base / "factory.json").write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(socketserver.BaseServer, "serve_forever", lambda self, *a, **k: None)
    code, out, err = _run_cli("--root", root, "serve")
    assert code == 0 and out.startswith("dashboard on http://127.0.0.1:") and err == ""
    code, out, _ = _run_cli("--root", root, "kaizen")
    assert code == 0 and out.strip() != ""


def test_check_reports_unknown_station_and_exits_one(tmp_path):
    root = make_root(tmp_path, {"build": {"kind": "script", "command": py(PASS)}}, ["nope"])
    code, out, _ = _run_cli("--root", root, "check")
    assert code == 1 and "unknown station 'nope'" in out


def test_root_is_found_from_a_subfolder(tmp_path, monkeypatch):
    root = make_root(tmp_path, {}, [])
    sub = Path(root, "deep", "er")
    sub.mkdir(parents=True)
    monkeypatch.delenv("FACTORY_ROOT", raising=False)
    assert cli.resolve_root(None, cwd=str(sub)) == str(Path(root).resolve())
    monkeypatch.setenv("FACTORY_ROOT", "/tmp/elsewhere")
    assert cli.resolve_root(None, cwd=str(sub)) == "/tmp/elsewhere"


def test_must_change_counts_content_that_refresh_merged_in(tmp_path):
    root_path = tmp_path / "factory"
    git_repo(root_path)
    stations = {"write": {"kind": "agent", "command": py(PASS), "prompt": "agents/write.md",
                          "must_change": True}}
    root = make_root(tmp_path, stations, ["write"], git={"base": "main", "integration": "integration"})
    add_unit(root, "a")
    gitwork.ensure(root, "a")
    tree = git(root_path, "rev-parse", "main^{tree}")
    other = git(root_path, "-c", "user.name=test", "-c", "user.email=test@example.com",
                "commit-tree", tree, "-p", "main", "-m", "integration moved")
    git(root_path, "update-ref", "refs/heads/integration", other)
    assert gitwork.refresh(root, "a") is not None  # a merge commit with no new content
    job = {"station": "write", "unit": "a", "title": "t", "run": "r1", "commit": True,
           "started": True, "gen": 0}
    end = conveyor.Conveyor(root)._commit(job, {"result": "pass", "checks": [], "cost_usd": 0.0, "note": ""})
    assert end["result"] == "fail"
    assert "no change" in end["note"]


def test_heartbeat_error_is_printed_once_and_the_loop_goes_on(tmp_path, capsys):
    root = make_root(tmp_path, {"write": {"kind": "script", "command": py(PASS)}}, ["write"])
    Path(root, "run", "conveyor.json").mkdir(parents=True)  # a directory cannot be replaced
    line = conveyor.Conveyor(root)
    line._beat()
    line.beat_at = None
    line._beat()
    captured = capsys.readouterr()
    assert (captured.out + captured.err).count("cannot write the heartbeat") == 1


def test_ledger_watch_error_falls_back_to_polling(tmp_path, monkeypatch):
    root = make_root(tmp_path, {"write": {"kind": "script", "command": py(PASS)}}, ["write"])

    def broken(*args, **kwargs):
        raise OSError(5, "input/output error")

    monkeypatch.setattr(conveyor.ledger, "wait", broken)
    monkeypatch.setattr(conveyor, "SLEEP_S", 0.01)
    conveyor.Conveyor(root)._sleep()  # must return, not raise


def test_each_new_stop_of_a_unit_gets_its_own_review(tmp_path, monkeypatch):
    root = make_root(tmp_path, {"bad": {"kind": "script", "command": py(FAIL)}}, ["bad"])
    monkeypatch.setattr(conveyor, "REVIEW_GAP_S", 0)
    line = conveyor.Conveyor(root)
    line.review_cfg = {"every_s": 1200, "command": ["unused"]}
    monkeypatch.setattr(line, "_work_review", lambda job, command: None)
    first = {"seq": 5, "reviews": [], "cost_today": 0.0, "asks": [],
             "units": [{"id": "a", "state": "stopped", "stopped_seq": 3}]}
    assert line._review(first) is True
    line.review_job = None
    second = {"seq": 9, "reviews": [], "cost_today": 0.0, "asks": [],
              "units": [{"id": "a", "state": "stopped", "stopped_seq": 7},
                        {"id": "c", "state": "working", "stopped_seq": None}]}
    assert line._review(second) is True


def test_review_gap_uses_the_last_review_time_from_the_ledger(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    root = make_root(tmp_path, {"bad": {"kind": "script", "command": py(FAIL)}}, ["bad"])
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = conveyor.Conveyor(root)
    line.review_cfg = {"every_s": 1200, "command": ["unused"]}
    monkeypatch.setattr(line, "_work_review", lambda job, command: None)
    restarted = {"seq": 4, "cost_today": 0.0, "asks": [], "units": [],
                 "reviews": [{"seq": 4, "ts": now, "seq_seen": 3}]}
    assert line._review(restarted) is False  # the review it wrote before the restart is the last one
    assert line.review_waiting is False
    later = {"seq": 9, "reviews": [{"seq": 4, "ts": now, "seq_seen": 3}], "cost_today": 0.0,
             "asks": [], "units": [{"id": "a", "state": "stopped", "stopped_seq": 7}]}
    assert line._review(later) is False  # inside the 60 s gap
    assert line.review_waiting is True


def test_merge_checks_get_a_deadline_and_report_each_process(tmp_path, monkeypatch):
    root = make_root(tmp_path, {"merge": {"kind": "script", "builtin": "merge", "timeout_s": 5}},
                     ["merge"])
    seen = {}

    def fake_merge(root_arg, unit, checks, run_checks):
        seen["result"] = run_checks(checks, "cwd")
        return {"ok": True, "checks": seen["result"], "note": ""}

    def fake_run_checks(items, cwd, root_arg, unit, log, deadline=None, on_start=None, env=None,
                        halt=None):
        seen["deadline"] = deadline
        seen["on_start"] = on_start
        return [{"name": "g", "ok": True}]

    monkeypatch.setattr(conveyor.gitwork, "merge", fake_merge)
    monkeypatch.setattr(conveyor.runner, "run_checks", fake_run_checks)
    line = conveyor.Conveyor(root)
    job = {"run": "r1", "unit": "a", "station": "merge", "title": "t", "gen": 0}
    before = time.monotonic()
    line._work_merge(job, {"kind": "script", "builtin": "merge", "timeout_s": 5})
    assert before + 4 <= seen["deadline"] <= time.monotonic() + 5
    assert seen["on_start"] is not None
    assert line.results.get()["end"]["result"] == "pass"


def test_refused_step_end_becomes_a_fail_end_and_frees_the_slot(tmp_path, monkeypatch):
    stations = {"write": {"kind": "script", "command": py(PASS)}}
    root = make_root(tmp_path, stations, ["write"])
    add_unit(root, "a")
    ledger.append(root, [{"type": "step_start", "unit": "a", "step": 0, "station": "write",
                          "run": "r1", "attempt": 1, "pid": 1234, "pid_start": 77}],
                  by="conveyor")
    line = conveyor.Conveyor(root)
    job = {"station": "write", "unit": "a", "title": "t", "run": "r1", "commit": False,
           "started": True, "gen": 0, "step": 0, "route": ["write"], "attempt": 1}
    line.jobs["r1"] = job
    real = line._append
    calls = []

    def refuse_first(events):
        calls.append(events)
        if len(calls) == 1:
            raise ledger.LedgerError("refused: too long")
        return real(events)

    monkeypatch.setattr(line, "_append", refuse_first)
    assert line._write_end(job, {"result": "pass", "checks": [], "cost_usd": 0.0, "note": ""})
    assert "r1" not in line.jobs
    ends = of_type(root, "step_end", "a")
    assert ends and ends[-1]["result"] == "fail"
    assert "refused: too long" in ends[-1]["note"]


def test_refused_step_end_before_any_start_writes_nothing_and_frees_the_slot(tmp_path, monkeypatch):
    stations = {"write": {"kind": "script", "command": py(PASS)}}
    root = make_root(tmp_path, stations, ["write"])
    add_unit(root, "a")
    line = conveyor.Conveyor(root)
    job = {"station": "write", "unit": "a", "title": "t", "run": "r2", "commit": False,
           "started": False, "gen": 0, "step": 0, "route": ["write"], "attempt": 1}
    line.jobs["r2"] = job

    def refuse(events):
        raise ledger.LedgerError("refused: no room")

    monkeypatch.setattr(line, "_append", refuse)
    assert line._write_end(job, {"result": "pass", "checks": [], "cost_usd": 0.0, "note": ""})
    assert "r2" not in line.jobs
    assert of_type(root, "step_end", "a") == []


def test_failure_of_a_step_started_before_resume_does_not_count_toward_line_stop(tmp_path):
    root = make_root(tmp_path, {"bad": {"kind": "script", "command": py(FAIL)}}, ["bad"],
                     stop_after=2)
    line = conveyor.Conveyor(root)
    line.paused_seen = {"bad"}
    line._line_stop({"stations": {"bad": {}}})  # the station was resumed
    assert line.generation["bad"] == 1
    job = {"station": "bad", "unit": "a", "gen": 0, "run": "r1"}  # started while paused
    line.jobs["r1"] = job
    line._finish(job, {"result": "fail", "checks": [], "cost_usd": 0.0, "note": "x"})
    assert "bad" not in line.streak


def test_until_idle_is_not_idle_while_a_review_waits_for_the_gap(tmp_path, monkeypatch):
    root = make_root(tmp_path, {"bad": {"kind": "script", "command": py(FAIL)}}, ["bad"])
    line = conveyor.Conveyor(root)
    line.review_cfg = {"every_s": 1200, "command": ["unused"]}
    monkeypatch.setattr(line, "_work_review", lambda job, command: None)
    stopped = {"seq": 9, "cost_today": 0.0, "asks": [], "stations": {},
               "reviews": [{"seq": 4, "ts": _stamp(time.time()), "seq_seen": 4}],
               "units": [{"id": "a", "state": "stopped", "stopped_seq": 7}]}
    assert line._review(stopped) is False  # the stop is due, but the 60 s gap holds it
    assert line.review_waiting is True
    assert line._quiet(False) is False  # so the line is not idle yet
    stopped["reviews"][0]["ts"] = _stamp(time.time() - 61)  # the gap has passed
    assert line._review(stopped) is True
    assert line.review_waiting is False


def test_no_review_or_day_cap_lets_until_idle_end(tmp_path, monkeypatch):
    root = make_root(tmp_path, {"bad": {"kind": "script", "command": py(FAIL)}}, ["bad"],
                     budget={"run_usd": 1, "day_usd": 1})
    line = conveyor.Conveyor(root)
    line.review_cfg = {"every_s": 1200, "command": ["unused"]}
    monkeypatch.setattr(line, "_work_review", lambda job, command: None)
    capped = {"seq": 9, "cost_today": 1.0, "asks": [], "stations": {},
              "reviews": [{"seq": 4, "ts": _stamp(time.time()), "seq_seen": 4}],
              "units": [{"id": "a", "state": "stopped", "stopped_seq": 7}]}
    assert line._review(capped) is False  # the day cap is reached
    assert line.review_waiting is False and line._quiet(False) is True
    line.review_cfg = {}  # no review configured
    assert line._review(capped) is False
    assert line.review_waiting is False and line._quiet(False) is True


LIMIT_TEXT = "rescue limit reached: ask the user"


def _cli(*args):
    """Run the command line in-process; return (exit code, stderr)."""
    err = io.StringIO()
    with redirect_stderr(err), redirect_stdout(io.StringIO()):
        code = cli.main(list(args))
    return code, err.getvalue()


def _post_answer(root, fields):
    """Send an answer through the dashboard server's /api/answer path and return the status."""
    srv = make_server(root, 0)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
        conn.request("POST", "/api/answer", json.dumps(fields),
                     {"Content-Type": "application/json"})
        status = conn.getresponse().status
        conn.close()
        return status
    finally:
        srv.shutdown()
        srv.server_close()


def _stopped_unit_while_another_works(tmp_path, monkeypatch):
    """Unit a stops at its only station; unit b works for a long time. Review command set."""
    monkeypatch.setattr(conveyor, "REVIEW_GAP_S", 0)
    stations = {"bad": {"kind": "script", "command": py(FAIL)},
                "slow": {"kind": "script", "command": py(SLOW)}}
    root = make_root(tmp_path, stations, ["bad"], review={"every_s": 1200, "command": py(REVIEW)})
    add_unit(root, "a", ["bad"])
    add_unit(root, "b", ["slow"])
    line, thread = run_in_thread(root)
    assert wait_for(lambda: unit_of(root, "a")["state"] == "stopped", 20)
    assert wait_for(lambda: len(of_type(root, "review")) >= 1, 20)
    code, err = _cli("--root", root, "ask", "--id", "a-q", "--title", "Units",
                     "--question", "Metric or imperial?", "--kind", "choice",
                     "--option", "metric=Metric", "--option", "imperial=Imperial",
                     "--recommend", "metric", "--unit", "a")
    assert code == 0, err
    return root, line, thread


def test_answered_choice_on_stopped_unit_starts_review_at_once(tmp_path, monkeypatch):
    root, line, thread = _stopped_unit_while_another_works(tmp_path, monkeypatch)
    try:
        before = len(of_type(root, "review"))
        ledger.append(root, [{"type": "answer", "ask": "a-q", "rev": 1, "answer": "metric",
                              "note": ""}], by="user")
        started = time.monotonic()
        assert wait_for(lambda: len(of_type(root, "review")) > before, 10), \
            "no review within 10 s of the answer"
        assert time.monotonic() - started < 5
    finally:
        line.stopping = True
        thread.join(10)


def test_changed_answer_on_stopped_unit_starts_review_again(tmp_path, monkeypatch):
    root, line, thread = _stopped_unit_while_another_works(tmp_path, monkeypatch)
    try:
        ledger.append(root, [{"type": "answer", "ask": "a-q", "rev": 1, "answer": "metric",
                              "note": ""}], by="user")
        assert wait_for(lambda: len(of_type(root, "review")) >= 2, 10)
        before = len(of_type(root, "review"))
        ledger.append(root, [{"type": "answer", "ask": "a-q", "rev": 1, "answer": "imperial",
                              "note": ""}], by="user")
        assert wait_for(lambda: len(of_type(root, "review")) > before, 10), \
            "a changed answer did not start a review"
    finally:
        line.stopping = True
        thread.join(10)


def test_answer_at_a_human_station_starts_no_review(tmp_path, monkeypatch):
    monkeypatch.setattr(conveyor, "REVIEW_GAP_S", 0)
    stations = {"review": {"kind": "human"}, "slow": {"kind": "script", "command": py(SLOW)}}
    root = make_root(tmp_path, stations, ["review"], review={"every_s": 1200, "command": py(REVIEW)})
    add_unit(root, "h", ["review"])
    add_unit(root, "b", ["slow"])
    line, thread = run_in_thread(root)
    try:
        assert wait_for(lambda: any(a["id"] == "h-review" and a["state"] == "open"
                                    for a in ledger.load(root)["asks"]), 20)
        before = len(of_type(root, "review"))
        ledger.append(root, [{"type": "answer", "ask": "h-review", "rev": 1, "answer": "yes",
                              "note": ""}], by="user")
        assert wait_for(lambda: unit_of(root, "h")["state"] == "done", 10)
        time.sleep(2)
        assert len(of_type(root, "review")) == before
    finally:
        line.stopping = True
        thread.join(10)


def test_user_answer_gives_a_stopped_unit_its_rescues_back(tmp_path, monkeypatch):
    stations = {"bad": {"kind": "script", "command": py(FAIL)},
                "ok": {"kind": "script", "command": py(PASS)}}
    root = make_root(tmp_path, stations, ["bad"],
                     review={"every_s": 1200, "command": [], "max_rescues": 2})
    add_unit(root, "u", ["bad"])
    add_unit(root, "w", ["ok"])
    run_idle(root)
    monkeypatch.setenv("FACTORY_ACTOR", "orchestrator")
    for note in ("fix one", "fix two"):
        assert _cli("--root", root, "retry", "u", "--note", note)[0] == 0
        run_idle(root)
    assert unit_of(root, "u")["state"] == "stopped" and unit_of(root, "u")["rescues"] == 2
    assert _cli("--root", root, "ask", "--id", "u-ask", "--title", "Build",
                "--question", "Metric or imperial?", "--kind", "text", "--unit", "u")[0] == 0
    assert _cli("--root", root, "ask", "--id", "w-ask", "--title", "Other",
                "--question", "Anything?", "--kind", "text", "--unit", "w")[0] == 0
    code, err = _cli("--root", root, "retry", "u", "--note", "fix three")
    assert code == 1 and LIMIT_TEXT in err
    assert _post_answer(root, {"ask": "w-ask", "rev": 1, "answer": "text", "note": "other"}) == 200
    code, err = _cli("--root", root, "retry", "u", "--note", "fix three")
    assert code == 1 and LIMIT_TEXT in err, "an answer to another unit's ask reset the rescues"
    assert _post_answer(root, {"ask": "u-ask", "rev": 1, "answer": "text",
                               "note": "use metric"}) == 200
    assert _cli("--root", root, "retry", "u", "--note", "use metric")[0] == 0
    assert unit_of(root, "u")["rescues"] == 1



def _stamp(epoch):
    """A ledger time for an epoch second, as the ledger writes it."""
    from datetime import datetime, timezone
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _mark(name, sleep_s=0):
    """An argv that sleeps, then creates the file name in the factory root."""
    return py(f"import os, pathlib, time\ntime.sleep({sleep_s})\n"
              f"pathlib.Path(os.environ['FACTORY_ROOT'], '{name}').touch()\n")


def _merge_root(tmp_path, checks, timeout_s=10):
    """A git factory whose only station is a merge with these checks, and one unit a."""
    root_path = tmp_path / "factory"
    git_repo(root_path)
    stations = {"merge": {"kind": "script", "builtin": "merge", "timeout_s": timeout_s,
                          "retries": 0, "checks": checks}}
    root = make_root(tmp_path, stations, ["merge"], git={"base": "main", "integration": "integration"})
    git(root_path, "add", "factory.json", "agents")
    git(root_path, "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm",
        "config")
    add_unit(root, "a", ["merge"])
    return root


REVIEW_HOLD = (
    "import os, pathlib, sys, time\n"
    "root = pathlib.Path(os.environ['FACTORY_ROOT'])\n"
    "sys.stdin.read()\n"
    "with open(root / 'reviews.txt', 'a') as fh:\n"
    "    fh.write('run\\n')\n"
    "for _ in range(400):\n"
    "    if not (root / 'hold').exists():\n"
    "        break\n"
    "    time.sleep(0.05)\n"
    "print('REVIEW: held')\n"
)
REVIEW_WRITES = py(
    "import os, sys\n"
    f"sys.path.insert(0, {str(REPO)!r})\n"
    "from factory import ledger\n"
    "sys.stdin.read()\n"
    "ledger.append(os.environ['FACTORY_ROOT'], [{'type': 'goal', 'id': 'g' + os.urandom(3).hex(),"
    " 'title': 'Note', 'priority': 0}], by='orchestrator')\n"
    "print('REVIEW: wrote')\n")


def test_merge_deadline_starts_with_the_checks_not_the_wait_for_the_lock(tmp_path):
    root = _merge_root(tmp_path, [{"name": "first", "command": _mark("first.done")},
                                  {"name": "second", "command": _mark("second.done")}], timeout_s=1)
    Path(root, "run").mkdir(exist_ok=True)
    holder = open(Path(root, "run", "merge.lock"), "a")
    fcntl.flock(holder, fcntl.LOCK_EX)
    line, thread = run_in_thread(root)
    try:
        time.sleep(2.5)  # the merge waits for the lock for longer than its timeout_s
        fcntl.flock(holder, fcntl.LOCK_UN)
        assert wait_for(lambda: unit_of(root, "a")["state"] == "done", 20)
    finally:
        line.stopping = True
        thread.join(10)
        holder.close()
    assert Path(root, "first.done").exists() and Path(root, "second.done").exists()


def test_deadline_between_two_checks_gives_each_check_a_result_and_fails(tmp_path):
    checks = [{"name": "first", "command": _mark("first.done", 0.4)},
              {"name": "second", "command": py("import time\ntime.sleep(5)\n")},
              {"name": "third", "command": _mark("third.done")}]
    root = _merge_root(tmp_path, checks, timeout_s=1)
    run_idle(root)
    end = of_type(root, "step_end", "a")[-1]
    assert end["result"] == "fail"
    assert [c["name"] for c in end["checks"]] == ["first", "second", "third"]
    assert [c["ok"] for c in end["checks"]] == [True, False, False]
    assert "timed out" in end["checks"][1]["tail"]
    assert "not run" in end["checks"][2]["tail"]
    assert Path(root, "first.done").exists() and not Path(root, "third.done").exists()


def test_answer_during_a_review_starts_another_review_after_a_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(conveyor, "REVIEW_GAP_S", 0)
    stations = {"bad": {"kind": "script", "command": py(FAIL)}}
    root = make_root(tmp_path, stations, ["bad"], review={"every_s": 1200, "command": py(REVIEW_HOLD)})
    Path(root, "hold").touch()
    add_unit(root, "a", ["bad"])
    line, thread = run_in_thread(root)
    try:
        assert wait_for(lambda: Path(root, "reviews.txt").exists(), 20), "no review started"
        code, err = _cli("--root", root, "ask", "--id", "q", "--title", "Note",
                         "--question", "Anything?", "--kind", "text")
        assert code == 0, err
        ledger.append(root, [{"type": "answer", "ask": "q", "rev": 1, "answer": "text",
                              "note": "more"}], by="user")
        Path(root, "hold").unlink()  # the first review ends after the answer
        assert wait_for(lambda: len(of_type(root, "review")) >= 1, 20)
    finally:
        line.stopping = True
        thread.join(10)
    line, thread = run_in_thread(root)  # a restart in between
    try:
        assert wait_for(lambda: len(of_type(root, "review")) >= 2, 20), \
            "no second review after the restart"
        time.sleep(2)
        assert len(of_type(root, "review")) == 2, "reviews did not stop"
    finally:
        line.stopping = True
        thread.join(10)


def test_orchestrator_writes_do_not_make_reviews_endless(tmp_path, monkeypatch):
    monkeypatch.setattr(conveyor, "REVIEW_GAP_S", 0)
    stations = {"bad": {"kind": "script", "command": py(FAIL)}}
    root = make_root(tmp_path, stations, ["bad"],
                     review={"every_s": 1200, "command": REVIEW_WRITES})
    add_unit(root, "a", ["bad"])
    line, thread = run_in_thread(root)
    try:
        assert wait_for(lambda: len(of_type(root, "review")) >= 1, 20)
        time.sleep(3)  # several turns with the unit still stopped
        assert len(of_type(root, "review")) == 1
        assert [e for e in read_events(root) if e.get("by") == "orchestrator"]
    finally:
        line.stopping = True
        thread.join(10)


def test_until_idle_runs_a_review_for_an_answer_given_while_the_line_was_down(tmp_path, monkeypatch):
    monkeypatch.setattr(conveyor, "REVIEW_GAP_S", 0)
    stations = {"bad": {"kind": "script", "command": py(FAIL)}}
    root = make_root(tmp_path, stations, ["bad"], review={"every_s": 1200, "command": py(REVIEW)})
    add_unit(root, "a", ["bad"])
    run_idle(root)
    assert len(of_type(root, "review")) == 1
    code, err = _cli("--root", root, "ask", "--id", "q", "--title", "Note",
                     "--question", "Anything?", "--kind", "text")
    assert code == 0, err
    ledger.append(root, [{"type": "answer", "ask": "q", "rev": 1, "answer": "text",
                          "note": "more"}], by="user")
    run_idle(root)
    assert len(of_type(root, "review")) == 2


def test_stop_during_the_first_merge_check_loses_the_step_and_starts_no_more_checks(tmp_path):
    slow = (
        "import os, pathlib, sys, time\n"
        "p = pathlib.Path(os.environ['FACTORY_ROOT'], 'phase')\n"
        "if p.exists():\n    sys.exit(0)\n"
        "p.touch()\n"
        "time.sleep(60)\n"
    )
    root = _merge_root(tmp_path, [{"name": "first", "command": py(slow)},
                                  {"name": "second", "command": _mark("second.done")}])
    code = "import sys; from factory import conveyor; sys.exit(conveyor.Conveyor(sys.argv[1]).run())"
    proc = subprocess.Popen([PY, "-c", code, root], cwd=REPO)
    try:
        started = wait_for(lambda: of_type(root, "step_start", "a"), 10)
        assert started, "the merge never started"
        child = started[0]["pid"]
        assert wait_for(lambda: Path(root, "phase").exists(), 10)
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(15) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
    assert wait_for(lambda: not _alive(child), 1.0), "a check process is left after the stop"
    assert not Path(root, "second.done").exists(), "a check started after the stop"
    assert [e["result"] for e in of_type(root, "step_end", "a")] == ["lost"]
    run_idle(root)  # a restart runs the step again
    assert [e["result"] for e in of_type(root, "step_end", "a")] == ["lost", "pass"]
    assert unit_of(root, "a")["state"] == "done"


def _integration_sha(root_path):
    """The sha of the integration branch, or an empty string when it does not exist."""
    done = subprocess.run(["git", "-C", str(root_path), "rev-parse", "-q", "--verify",
                           "refs/heads/integration"], capture_output=True, text=True)
    return done.stdout.strip()


def test_join_deadline_between_two_checks_fails_and_integration_stays_at_old_sha(tmp_path):
    root_path = tmp_path / "factory"
    git_repo(root_path)
    checks = [{"name": "first", "command": _mark("first.done", 0.4)},
              {"name": "second", "command": py("import time\ntime.sleep(5)\n")},
              {"name": "third", "command": _mark("third.done")}]
    stations = {
        "write": {"kind": "agent", "command": py(WRITE), "prompt": "agents/write.md"},
        "merge": {"kind": "script", "builtin": "merge", "timeout_s": 1, "retries": 0,
                  "checks": checks},
    }
    root = make_root(tmp_path, stations, ["write", "merge"],
                     git={"base": "main", "integration": "integration"})
    git(root_path, "add", "factory.json", "agents")
    git(root_path, "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm",
        "config")
    base = git(root_path, "rev-parse", "main")
    add_unit(root, "a")
    run_idle(root)
    end = of_type(root, "step_end", "a")[-1]
    assert end["result"] == "fail"
    assert [c["ok"] for c in end["checks"]] == [True, False, False]
    assert not Path(root, "third.done").exists()
    assert _integration_sha(root_path) == base
    assert "b.txt" not in git(root_path, "ls-tree", "--name-only", "main").split()


def test_user_checkout_of_integration_refuses_merge_then_retry_after_switch_merges(tmp_path):
    root_path = tmp_path / "factory"
    git_repo(root_path)
    stations = {
        "write": {"kind": "agent", "command": py(WRITE), "prompt": "agents/write.md"},
        "merge": {"kind": "script", "builtin": "merge",
                  "checks": [{"name": "guard", "command": py(GUARD)}]},
    }
    root = make_root(tmp_path, stations, ["write", "merge"],
                     git={"base": "main", "integration": "integration"})
    git(root_path, "add", "factory.json", "agents")
    git(root_path, "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm",
        "config")
    add_unit(root, "good")
    run_idle(root)
    assert unit_of(root, "good")["state"] == "done"
    git(root_path, "switch", "integration")
    head = git(root_path, "rev-parse", "HEAD")
    integration = _integration_sha(root_path)
    add_unit(root, "b")
    run_idle(root)
    end = of_type(root, "step_end", "b")[-1]
    assert end["result"] == "fail"
    assert "is checked out at" in end["note"] and "switch that folder" in end["note"]
    assert git(root_path, "rev-parse", "HEAD") == head
    assert git(root_path, "symbolic-ref", "--short", "HEAD") == "integration"
    assert _integration_sha(root_path) == integration
    assert not Path(root_path, "b.txt").exists()
    assert Path(root_path, "README.md").read_text(encoding="utf-8") == "base\n"
    git(root_path, "switch", "main")
    assert _cli("--root", root, "retry", "b", "--note", "switched")[0] == 0
    run_idle(root)
    assert unit_of(root, "b")["state"] == "done"
    assert git(root_path, "show", "integration:b.txt") == "done"


def write_file(name):
    """An argv for a script that writes one file in the unit worktree."""
    return py(f"import pathlib; pathlib.Path({name!r}).write_text('x\\n')")


def test_script_station_with_commit_true_commits_its_files(tmp_path):
    root_path = tmp_path / "factory"
    git_repo(root_path)
    stations = {"build": {"kind": "script", "command": write_file("out.txt"), "commit": True}}
    root = make_root(tmp_path, stations, ["build"], git={"base": "main", "integration": "integration"})
    add_unit(root, "a")
    run_idle(root)
    assert unit_of(root, "a")["state"] == "done"
    assert git(root_path, "show", "unit/a:out.txt") == "x"


def test_script_station_without_commit_leaves_its_files_uncommitted(tmp_path):
    root_path = tmp_path / "factory"
    git_repo(root_path)
    stations = {"build": {"kind": "script", "command": write_file("out.txt")}}
    root = make_root(tmp_path, stations, ["build"], git={"base": "main", "integration": "integration"})
    add_unit(root, "a")
    run_idle(root)
    assert unit_of(root, "a")["state"] == "done"
    assert Path(root_path, "run", "worktrees", "a", "out.txt").is_file()
    assert "out.txt" not in git(root_path, "ls-tree", "--name-only", "unit/a").split()


def test_merge_fails_when_only_uncommitted_files_are_left_to_merge(tmp_path):
    root_path = tmp_path / "factory"
    git_repo(root_path)
    stations = {"build": {"kind": "script", "command": write_file("out.txt")},
                "merge": {"kind": "script", "builtin": "merge"}}
    root = make_root(tmp_path, stations, ["build", "merge"],
                     git={"base": "main", "integration": "integration"})
    add_unit(root, "a")
    run_idle(root)
    merge_end = of_type(root, "step_end", "a")[-1]
    assert merge_end["result"] == "fail"
    assert merge_end["note"] == ('uncommitted files would be lost: out.txt; '
                                 'set "commit": true on the station that writes them')
    assert Path(root_path, "run", "worktrees", "a", "out.txt").is_file()
    assert "out.txt" not in git(root_path, "ls-tree", "--name-only", "integration").split()


def test_merge_passes_and_names_the_files_it_leaves_out(tmp_path):
    root_path = tmp_path / "factory"
    git_repo(root_path)
    stations = {"build": {"kind": "script", "command": write_file("good.txt"), "commit": True},
                "scratch": {"kind": "script", "command": write_file("scratch.txt")},
                "merge": {"kind": "script", "builtin": "merge"}}
    root = make_root(tmp_path, stations, ["build", "scratch", "merge"],
                     git={"base": "main", "integration": "integration"})
    add_unit(root, "a")
    run_idle(root)
    assert unit_of(root, "a")["state"] == "done"
    merge_end = of_type(root, "step_end", "a")[-1]
    assert merge_end["result"] == "pass"
    assert merge_end["note"].startswith("merged unit/a; uncommitted files would be lost: scratch.txt")
    assert git(root_path, "show", "integration:good.txt") == "x"
    assert "scratch.txt" not in git(root_path, "ls-tree", "--name-only", "integration").split()
    assert Path(root_path, "run", "worktrees", "a", "scratch.txt").is_file()


def test_unit_needing_an_approval_runs_after_the_answer_even_once_its_unit_moved_on(tmp_path):
    stations = {"build": {"kind": "script", "command": py(PASS)},
                "approve": {"kind": "human"},
                "merge": {"kind": "script", "command": py(PASS)}}
    root = make_root(tmp_path, stations, ["build", "approve", "merge"])
    add_unit(root, "a")
    run_idle(root)
    assert unit_of(root, "a")["state"] == "needs_human"
    ledger.append(root, [{"type": "unit", "id": "b", "goal": "g", "title": "Unit b",
                          "route": ["build"], "needs": ["ask:a-approve"]}], by="cli")
    run_idle(root)
    assert unit_of(root, "b")["waiting_on"] == ["ask:a-approve"]
    assert of_type(root, "step_start", "b") == []
    ledger.append(root, [{"type": "answer", "ask": "a-approve", "rev": 1, "answer": "yes",
                          "note": ""}], by="user")
    run_idle(root)
    assert unit_of(root, "a")["state"] == "done"
    assert unit_of(root, "b")["state"] == "done"
    answered = next(a for a in ledger.load(root)["asks"] if a["id"] == "a-approve")
    assert of_type(root, "step_start", "b")[0]["seq"] > answered["answer_seq"]


# Review rules: failed reviews, timer triggers, the poll wait and the day cap.
# Fake review commands (scripts, no model) and a fake clock for the direct checks.

REVIEW_FLAKY = (
    "import os, pathlib, sys\n"
    "sys.stdin.read()\n"
    "p = pathlib.Path(os.environ['FACTORY_ROOT'], 'review-tried')\n"
    "if p.exists():\n"
    "    print('REVIEW: handled')\n"
    "    sys.exit(0)\n"
    "p.touch()\n"
    "sys.exit(1)\n"
)
REVIEW_IGNORES = "import sys\nsys.stdin.read()\nprint('REVIEW: looked, changed nothing')\n"
REVIEW_FAILS = "import sys\nsys.stdin.read()\nsys.exit(1)\n"
REVIEW_HUGE = "import sys\nsys.stdin.read()\nprint('x' * 30000)\nsys.exit(1)\n"
REVIEW_SILENT = "import sys\nsys.stdin.read()\n"
CLOCK_T0 = 1_800_000_000  # a whole epoch second, so the ledger stamps are exact


class FakeClock:
    """Stands in for the time module inside conveyor: time() returns what the test sets."""

    monotonic = staticmethod(time.monotonic)  # taken before the method below shadows the name
    sleep = staticmethod(time.sleep)

    def __init__(self, now):
        self.now = now

    def time(self):
        return self.now


def _chain(count):
    """count reviews that each changed nothing: review i has seq i+2 and seq_seen i+1, all ok."""
    return [{"seq": i + 2, "seq_seen": i + 1, "ts": _stamp(CLOCK_T0), "summary": "",
             "cost_usd": 0.0, "ok": True} for i in range(count)]


def _review_state(reviews, units, seq, asks=(), cost=0.0):
    """A state dict with the keys the review rules read."""
    return {"seq": seq, "reviews": reviews, "units": list(units), "asks": list(asks),
            "stations": {}, "cost_today": cost}


def _review_line(root, monkeypatch, every_s=100):
    """A conveyor on the fake clock whose review worker does nothing."""
    clock = FakeClock(CLOCK_T0)
    monkeypatch.setattr(conveyor, "time", clock)
    line = conveyor.Conveyor(root)
    line.review_cfg = {"every_s": every_s, "command": ["unused"]}
    monkeypatch.setattr(line, "_work_review", lambda job, command: None)
    return line, clock


def test_failed_review_is_recorded_not_ok_and_the_same_stop_is_reviewed_again(tmp_path, monkeypatch):
    monkeypatch.setattr(conveyor, "REVIEW_GAP_S", 0.2)
    monkeypatch.setattr(attention, "MIN_GAP_S", 0.2)
    stations = {"bad": {"kind": "script", "command": py(FAIL)}}
    root = make_root(tmp_path, stations, ["bad"], review={"every_s": 1200, "command": py(REVIEW_FLAKY)})
    add_unit(root, "a", ["bad"])
    line, thread = run_in_thread(root)
    try:
        assert wait_for(lambda: len(of_type(root, "review")) >= 2, 30), \
            "no second review after the failed one"
    finally:
        line.stopping = True
        thread.join(10)
    first, second = of_type(root, "review")[:2]
    assert first["ok"] is False and first["summary"].startswith("review failed: "), first
    assert second["ok"] is True and second["summary"] == "handled", second
    assert second["seq_seen"] >= unit_of(root, "a")["stopped_seq"]


def test_review_that_ignores_a_stopped_unit_is_polled_again_with_no_new_events(tmp_path, monkeypatch):
    monkeypatch.setattr(conveyor, "REVIEW_GAP_S", 0.2)
    monkeypatch.setattr(attention, "MIN_GAP_S", 0.2)
    stations = {"bad": {"kind": "script", "command": py(FAIL)}}
    root = make_root(tmp_path, stations, ["bad"], review={"every_s": 1, "command": py(REVIEW_IGNORES)})
    add_unit(root, "a", ["bad"])
    line, thread = run_in_thread(root)
    try:
        assert wait_for(lambda: len(of_type(root, "review")) >= 1, 20)
        before = [e["type"] for e in read_events(root) if e["type"] != "review"]
        assert wait_for(lambda: len(of_type(root, "review")) >= 3, 30), \
            "the stopped unit was not polled again"
    finally:
        line.stopping = True
        thread.join(10)
    assert all(r["ok"] is True for r in of_type(root, "review"))
    assert [e["type"] for e in read_events(root) if e["type"] != "review"] == before


def test_failed_review_with_a_huge_last_line_is_recorded_and_cut(tmp_path):
    stations = {"bad": {"kind": "script", "command": py(FAIL)}}
    root = make_root(tmp_path, stations, ["bad"], review={"every_s": 1200, "command": py(REVIEW_HUGE)})
    add_unit(root, "a", ["bad"])
    line, thread = run_in_thread(root)
    try:
        assert wait_for(lambda: len(of_type(root, "review")) >= 1, 30), "no review was recorded"
        assert wait_for(lambda: line.review_job is None, 30), "review_job was never cleared"
    finally:
        line.stopping = True
        thread.join(10)
    reviews = of_type(root, "review")
    assert len(reviews) == 1, reviews
    assert reviews[0]["ok"] is False
    assert reviews[0]["summary"].startswith("review failed: ")
    assert len(reviews[0]["summary"]) <= conveyor.SUMMARY_CHARS
    assert line.review_job is None


def test_every_s_0_with_a_stop_that_the_review_ignores_runs_one_review_and_ends(tmp_path, monkeypatch):
    stations = {"bad": {"kind": "script", "command": py(FAIL)}}
    root = make_root(tmp_path, stations, ["bad"], review={"every_s": 0, "command": py(REVIEW_SILENT)})
    add_unit(root, "a", ["bad"])
    line = conveyor.Conveyor(root)
    thread = threading.Thread(target=line.run, kwargs={"until_idle": True}, daemon=True)
    thread.start()
    thread.join(60)
    ended = not thread.is_alive()
    line.stopping = True
    thread.join(10)
    assert ended, "run --until-idle did not end"
    assert len(of_type(root, "review")) == 1


def test_until_idle_ends_with_an_always_failing_review(tmp_path, monkeypatch):
    monkeypatch.setattr(conveyor, "REVIEW_GAP_S", 0.2)
    monkeypatch.setattr(attention, "MIN_GAP_S", 0.2)
    stations = {"bad": {"kind": "script", "command": py(FAIL)}}
    root = make_root(tmp_path, stations, ["bad"], review={"every_s": 1200, "command": py(REVIEW_FAILS)})
    add_unit(root, "a", ["bad"])
    line = conveyor.Conveyor(root)
    thread = threading.Thread(target=line.run, kwargs={"until_idle": True}, daemon=True)
    thread.start()
    thread.join(60)
    try:
        assert not thread.is_alive(), "until-idle did not end"
    finally:
        line.stopping = True
        thread.join(10)
    reviews = of_type(root, "review")
    assert len(reviews) >= 3
    assert all(r["ok"] is False and r["summary"].startswith("review failed: ") for r in reviews)


def test_wait_after_a_review_that_changed_nothing_doubles(tmp_path, monkeypatch):
    root = make_root(tmp_path, {"bad": {"kind": "script", "command": py(FAIL)}}, ["bad"])
    line, clock = _review_line(root, monkeypatch, every_s=100)
    stopped = [{"id": "a", "state": "stopped", "stopped_seq": 1}]
    for count, wait in ((1, 100), (2, 200), (3, 400)):
        state = _review_state(_chain(count), stopped, count + 1)
        clock.now = CLOCK_T0 + wait - 1
        assert line._review(state) is False and line.review_waiting is False, count
        clock.now = CLOCK_T0 + wait
        assert line._review(state) is True, count
        line.review_job = None


def test_quiet_factory_with_no_open_loops_and_no_new_events_gives_no_review(tmp_path, monkeypatch):
    root = make_root(tmp_path, {"bad": {"kind": "script", "command": py(FAIL)}}, ["bad"])
    line, clock = _review_line(root, monkeypatch)
    clock.now = CLOCK_T0 + 10 ** 6
    state = _review_state(_chain(2), [{"id": "a", "state": "done", "stopped_seq": None}], 3)
    assert line._review(state) is False
    assert line.review_waiting is False and line._quiet(False) is True


def test_stopped_unit_with_an_open_ask_gives_no_timed_review(tmp_path, monkeypatch):
    root = make_root(tmp_path, {"bad": {"kind": "script", "command": py(FAIL)}}, ["bad"])
    line, clock = _review_line(root, monkeypatch)
    ask = {"id": "a-review", "state": "open", "kind": "approve", "unit": "a", "title": "A",
           "answer_seq": None}
    stopped = {"id": "a", "state": "stopped", "stopped_seq": 1, "stopped_reason": "broke", "needs": []}
    state = _review_state(_chain(1), [stopped], 2, asks=[ask])
    clock.now = CLOCK_T0 + 10 ** 6
    assert line._review(state) is False
    assert line.review_waiting is False and line._quiet(False) is True


def test_day_cap_still_blocks_a_timed_review(tmp_path, monkeypatch):
    root = make_root(tmp_path, {"bad": {"kind": "script", "command": py(FAIL)}}, ["bad"],
                     budget={"run_usd": 1, "day_usd": 1})
    line, clock = _review_line(root, monkeypatch)
    stopped = [{"id": "a", "state": "stopped", "stopped_seq": 1}]
    state = _review_state(_chain(1), stopped, 2, cost=1.0)
    clock.now = CLOCK_T0 + 10 ** 6
    assert line._review(state) is False
    assert line.review_waiting is False and line._quiet(False) is True
    state["cost_today"] = 0.5  # under the cap: the same timed review is due
    assert line._review(state) is True
