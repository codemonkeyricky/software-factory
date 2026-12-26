"""Tests for the conveyor and the factory command line. Scripts only, no network, no model."""

import importlib
import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from factory import cli, conveyor, gitwork, ledger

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
    conveyor.Conveyor(root)._prepare({"unit": "a", "run": "r1", "commit": False}, "agent")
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
    real_import = importlib.import_module

    def fake_import(name, *args, **kwargs):
        if name in ("factory.server", "factory.metrics"):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(cli.importlib, "import_module", fake_import)
    assert _run_cli("--root", root, "serve")[0] == 1
    assert _run_cli("--root", root, "kaizen")[0] == 1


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
