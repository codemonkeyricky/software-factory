import os
import subprocess
import sys
import time

from factory import runner

PY = sys.executable


def _alive(pid):
    """True when pid is a running (not zombie) process."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return False
    return text[text.rindex(")") + 2:].split()[0] != "Z"


def _wait_file(path, timeout=5.0):
    """Wait until path exists and holds text; return its text."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if os.path.exists(path) and os.path.getsize(path) > 0:
            with open(path, encoding="utf-8") as fh:
                return fh.read().strip()
        time.sleep(0.05)
    raise AssertionError(f"no file {path}")


def _root(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    return root


def _unit(**kw):
    unit = {"id": "u1", "title": "Unit one", "brief": "Do it", "params": {"n": 2},
            "last_fail": None, "goto_note": None}
    unit.update(kw)
    return unit


def _step(root, station_spec, unit=None, run="r1", on_progress=None, on_start=None, worktree=None):
    config = {"stations": {"s": station_spec}}
    return runner.run_step(root, config, unit or _unit(), "s", run,
                           on_progress or (lambda d, t, n: None),
                           worktree=worktree, on_start=on_start)


def test_pass_has_empty_note_and_no_checks(tmp_path):
    root = _root(tmp_path)
    res = _step(root, {"kind": "script", "command": [PY, "-c", "print('hi')"]})
    assert res == {"result": "pass", "checks": [], "cost_usd": 0.0, "note": ""}


def test_fail_note_has_exit_code_and_last_line(tmp_path):
    root = _root(tmp_path)
    code = "import sys; print('a'); print('boom last'); sys.exit(3)"
    res = _step(root, {"kind": "script", "command": [PY, "-c", code], "checks": [
        {"name": "never", "command": [PY, "-c", "pass"]}]})
    assert res["result"] == "fail"
    assert res["note"] == "command exited 3: boom last"
    assert res["checks"] == []


def test_all_checks_run_after_one_fails(tmp_path):
    root = _root(tmp_path)
    checks = [
        {"name": "c1", "command": [PY, "-c", "import sys; print('bad'); sys.exit(1)"]},
        {"name": "c2", "command": [PY, "-c", "print('good')"]},
        {"name": "c3", "command": [PY, "-c", "import sys; sys.exit(4)"]},
    ]
    res = _step(root, {"kind": "script", "command": [PY, "-c", "pass"], "checks": checks})
    assert res["result"] == "fail"
    assert [c["name"] for c in res["checks"]] == ["c1", "c2", "c3"]
    assert [c["ok"] for c in res["checks"]] == [False, True, False]
    assert [c["exit"] for c in res["checks"]] == [1, 0, 4]
    assert res["checks"][0]["tail"].strip() == "bad"
    assert res["note"] == "check c1 failed"


def test_progress_is_rate_limited_and_last_one_is_kept(tmp_path):
    root = _root(tmp_path)
    code = ("print('FACTORY-PROGRESS 9/3 bad'); print('FACTORY-PROGRESS 1/5 a');"
            "print('FACTORY-PROGRESS 2/5 b'); print('FACTORY-PROGRESS 3/5 c');"
            "print('FACTORY-PROGRESS 4/5 d'); print('FACTORY-PROGRESS 5/5 e')")
    calls = []
    res = _step(root, {"kind": "script", "command": [PY, "-c", code]},
                on_progress=lambda d, t, n: calls.append((d, t, n)))
    assert res["result"] == "pass"
    assert calls == [(1, 5, "a"), (5, 5, "e")]


def test_timeout_kills_grandchild(tmp_path):
    root = _root(tmp_path)
    pidfile = tmp_path / "grandchild.pid"
    code = ("import subprocess, time; p = subprocess.Popen(['sleep', '60']);"
            f"open({str(pidfile)!r}, 'w').write(str(p.pid)); time.sleep(60)")
    start = time.monotonic()
    res = _step(root, {"kind": "script", "command": [PY, "-c", code], "timeout_s": 2})
    assert time.monotonic() - start < 15
    assert res["result"] == "fail"
    assert res["note"] == "timed out"
    grandchild = int(_wait_file(str(pidfile)))
    assert not _alive(grandchild)


def test_background_child_left_after_exit_is_killed(tmp_path):
    root = _root(tmp_path)
    pidfile = tmp_path / "bg.pid"
    code = ("import subprocess; p = subprocess.Popen(['sleep', '60']);"
            f"open({str(pidfile)!r}, 'w').write(str(p.pid))")
    res = _step(root, {"kind": "script", "command": [PY, "-c", code]})
    assert res["result"] == "pass"
    assert not _alive(int(_wait_file(str(pidfile))))


def test_missing_command_is_a_fail_not_an_exception(tmp_path):
    root = _root(tmp_path)
    res = _step(root, {"kind": "script", "command": ["no-such-command-xyz-123"]})
    assert res["result"] == "fail"
    assert "not found" in res["note"]


def test_placeholders_inside_an_item_are_replaced(tmp_path):
    root = _root(tmp_path)
    code = "import sys, pathlib; pathlib.Path(sys.argv[1]).write_text('x')"
    res = _step(root, {"kind": "script", "command": [PY, "-c", code, "{root}/out-{unit}.txt"]})
    assert res["result"] == "pass"
    assert (root / "out-u1.txt").read_text() == "x"


def test_shell_characters_stay_literal(tmp_path):
    root = _root(tmp_path)
    code = "import sys; sys.exit(0 if sys.argv[1] == 'a;b $(x) |' else 3)"
    res = _step(root, {"kind": "script", "command": [PY, "-c", code, "a;b $(x) |"]})
    assert res["result"] == "pass"


def test_children_get_factory_environment(tmp_path):
    root = _root(tmp_path)
    code = ("import os, sys; ok = os.environ['FACTORY_UNIT'] == 'u1' and "
            "os.environ['FACTORY_STATION'] == 's' and os.environ['FACTORY_RUN'] == 'r1' and "
            "os.environ['FACTORY_PARAMS'] == '{\"n\": 2}' and "
            "os.environ['FACTORY_ROOT'] == sys.argv[1]; sys.exit(0 if ok else 5)")
    res = _step(root, {"kind": "script", "command": [PY, "-c", code, str(root)]})
    assert res["result"] == "pass"


def test_on_start_gets_pid_and_start_for_checks_only_station(tmp_path):
    root = _root(tmp_path)
    seen = []
    checks = [{"name": "c1", "command": [PY, "-c", "pass"]}]
    res = _step(root, {"kind": "script", "command": [], "checks": checks},
                on_start=lambda pid, start: seen.append((pid, start)))
    assert res["result"] == "pass"
    assert len(seen) == 1
    assert seen[0][0] > 0 and seen[0][1]


def _agent_station(root, agent_code_path, extra_args=()):
    (root / "agents").mkdir(exist_ok=True)
    (root / "agents" / "x.md").write_text("STATION PROMPT\n", encoding="utf-8")
    return {"kind": "agent", "prompt": "agents/x.md", "timeout_s": 10,
            "command": [PY, str(agent_code_path), "{prompt_file}", *extra_args]}


def _fake_agent(tmp_path, body):
    path = tmp_path / "agent.py"
    path.write_text("import json, sys\nprompt = open(sys.argv[1]).read()\n" + body,
                    encoding="utf-8")
    return path


def test_agent_reads_prompt_and_reports_cost(tmp_path):
    root = _root(tmp_path)
    agent = _fake_agent(tmp_path, (
        "open(sys.argv[2], 'w').write(sys.stdin.read())\n"
        "print(json.dumps({'result': 'all done', 'total_cost_usd': 0.25, 'is_error': False}))\n"))
    seen = tmp_path / "seen.txt"
    station = _agent_station(root, agent, [str(seen)])
    res = _step(root, station, _unit(last_fail={"station": "build", "note": "tests broke",
                                                "checks": [{"name": "pytest", "tail": "boom"}]},
                                     goto_note="use the new API"))
    assert res["result"] == "pass"
    assert res["cost_usd"] == 0.25
    assert (root / "run" / "results" / "r1.txt").read_text() == "all done"
    text = seen.read_text()
    assert "STATION PROMPT" in text and "Unit one" in text and "Do it" in text
    assert "tests broke" in text and "use the new API" in text
    assert text == (root / "run" / "prompts" / "r1.md").read_text()


def test_agent_is_error_fails_with_cost(tmp_path):
    root = _root(tmp_path)
    agent = _fake_agent(tmp_path, (
        "print(json.dumps({'result': 'oops', 'total_cost_usd': 0.1, 'is_error': True}))\n"))
    res = _step(root, _agent_station(root, agent))
    assert res["result"] == "fail"
    assert res["cost_usd"] == 0.1


def test_agent_unreadable_output_costs_nothing_and_passes(tmp_path):
    root = _root(tmp_path)
    agent = _fake_agent(tmp_path, "print('not json at all')\n")
    res = _step(root, _agent_station(root, agent))
    assert res["result"] == "pass"
    assert res["cost_usd"] == 0.0


import pytest


@pytest.mark.parametrize("last_line", ["BLOCKED: no key", "VERDICT: FAIL tests red"])
def test_agent_blocked_or_verdict_fail_line_fails_with_that_line(tmp_path, last_line):
    root = _root(tmp_path)
    text = "thinking\n" + last_line
    agent = _fake_agent(tmp_path, (
        f"print(json.dumps({{'result': {text!r}, 'total_cost_usd': 0, 'is_error': False}}))\n"))
    res = _step(root, _agent_station(root, agent))
    assert res["result"] == "fail"
    assert res["note"] == last_line


def test_missing_prompt_file_starts_nothing(tmp_path):
    root = _root(tmp_path)
    seen = []
    station = {"kind": "agent", "prompt": "agents/none.md", "command": [PY, "-c", "pass"]}
    res = _step(root, station, on_start=lambda pid, start: seen.append(pid))
    assert res["result"] == "fail"
    assert "prompt" in res["note"]
    assert seen == []


def test_kill_group_refuses_wrong_pid_start(tmp_path):
    proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        start = runner._proc_start(proc.pid)
        assert runner.kill_group(proc.pid, "0") is False
        assert proc.poll() is None
        assert runner.kill_group(proc.pid, start) is True
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_run_checks_standalone_returns_results(tmp_path):
    root = _root(tmp_path)
    checks = [{"name": "a", "command": [PY, "-c", "pass"]},
              {"name": "b", "command": [PY, "-c", "import sys; sys.exit(2)"]}]
    results = runner.run_checks(checks, root, root, "u1", root / "run" / "logs" / "x.log")
    assert [r["ok"] for r in results] == [True, False]


def test_note_and_check_name_fit_the_ledger_limits(tmp_path):
    root = _root(tmp_path)
    long_line = "print('x' * 30000); import sys; sys.exit(3)"
    res = _step(root, {"kind": "script", "command": [PY, "-c", long_line]})
    assert res["result"] == "fail"
    assert len(res["note"]) <= runner.NOTE_CHARS
    checks = [{"name": "n" * 400, "command": [PY, "-c", "import sys; sys.exit(1)"]}]
    res = _step(root, {"kind": "script", "command": [PY, "-c", "pass"], "checks": checks})
    assert len(res["checks"][0]["name"]) <= runner.NAME_CHARS
    assert len(res["note"]) <= runner.NOTE_CHARS


def test_on_start_is_called_for_the_command_and_each_check(tmp_path):
    root = _root(tmp_path)
    seen = []
    checks = [{"name": "c1", "command": [PY, "-c", "pass"]},
              {"name": "c2", "command": [PY, "-c", "pass"]}]
    res = _step(root, {"kind": "script", "command": [PY, "-c", "pass"], "checks": checks},
                on_start=lambda pid, start: seen.append((pid, start)))
    assert res["result"] == "pass"
    assert len(seen) == 3
    assert all(pid > 0 and start for pid, start in seen)


def test_run_checks_reports_each_check_process(tmp_path):
    root = _root(tmp_path)
    seen = []
    checks = [{"name": "c1", "command": [PY, "-c", "pass"]},
              {"name": "c2", "command": [PY, "-c", "pass"]}]
    results = runner.run_checks(checks, str(root), str(root), "u1", str(root / "check.log"),
                                on_start=lambda pid, start: seen.append((pid, start)))
    assert [r["ok"] for r in results] == [True, True]
    assert len(seen) == 2
    assert all(pid > 0 and start for pid, start in seen)


def test_checks_cut_off_by_the_deadline_each_get_a_result(tmp_path):
    checks = [{"name": "a", "command": [sys.executable, "-c", "pass"]},
              {"name": "b", "command": [sys.executable, "-c", "import time; time.sleep(5)"]},
              {"name": "c", "command": [sys.executable, "-c", "pass"]}]
    results = runner.run_checks(checks, tmp_path, tmp_path, "u", str(tmp_path / "check.log"),
                                deadline=time.monotonic() + 1)
    assert [r["name"] for r in results] == ["a", "b", "c"]
    assert [r["ok"] for r in results] == [True, False, False]
    assert "timed out" in results[1]["tail"]
    assert results[2]["tail"] == "not run: out of time"


def test_halt_stops_a_check_before_it_starts(tmp_path):
    marker = tmp_path / "second"
    checks = [{"name": "a", "command": [sys.executable, "-c", "pass"]},
              {"name": "b", "command": [sys.executable, "-c",
                                        f"open({str(marker)!r}, 'w').close()"]}]
    answers = iter([False, True])
    results = runner.run_checks(checks, tmp_path, tmp_path, "u", str(tmp_path / "check.log"),
                                halt=lambda: next(answers))
    assert [r["ok"] for r in results] == [True, False]
    assert results[1]["tail"] == runner.NOT_RUN_STOPPED
    assert runner.stopped_checks(results)
    assert not marker.exists()
