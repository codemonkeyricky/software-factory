"""The command line: who writes events, the rescue limit, init's launcher, batch types and check."""

import io
import json
import os
import re
import subprocess
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from factory import cli, conveyor, ledger

ACTOR = "FACTORY_ACTOR"
LIMIT_TEXT = "rescue limit reached: ask the user"


def _run_cli(*args):
    """Run the command line in-process; return (exit code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(list(args))
    return code, out.getvalue(), err.getvalue()


def _write_json(path, data):
    """Write data as JSON to path, making the folder."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def _config(stations, route, **extra):
    """A factory.json dict with the given stations and route."""
    config = {"name": "line", "port": 8990, "stations": stations, "default_route": route,
              "station_stop_after": 3, "git": None}
    config.update(extra)
    return config


def _small_root(tmp_path, max_rescues=2):
    """A root with one goal and one unit u, review max_rescues, written by the cli."""
    root = tmp_path / "line"
    _write_json(root / "factory.json", _config(
        {"build": {"kind": "script", "command": ["true"]}}, ["build"],
        budget={"run_usd": 1, "day_usd": 10},
        review={"every_s": 1200, "command": [], "max_rescues": max_rescues}))
    add = _write_json(tmp_path / "add.json", [
        {"type": "goal", "id": "g", "title": "Goal", "priority": 0},
        {"type": "unit", "id": "u", "goal": "g", "title": "Unit"},
    ])
    assert _run_cli("--root", str(root), "add", add)[0] == 0
    return str(root)


def _served_file(root, ask_id, name):
    """Put a file where the dashboard serves an ask's named files from."""
    path = Path(root, "ledger", "files", ask_id, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("notes\n", encoding="utf-8")


def _events(root):
    """Every ledger line as a dict, oldest first."""
    text = Path(root, "ledger", "ledger.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _unit(root, unit_id="u"):
    """The ledger view of one unit."""
    return next(u for u in ledger.load(root)["units"] if u["id"] == unit_id)


def test_actor_comes_from_factory_actor(tmp_path, monkeypatch):
    monkeypatch.delenv(ACTOR, raising=False)
    root = _small_root(tmp_path)
    assert _events(root)[-1]["by"] == "cli"
    monkeypatch.setenv(ACTOR, "orchestrator")
    assert _run_cli("--root", root, "pause", "build", "--reason", "x")[0] == 0
    assert _events(root)[-1]["by"] == "orchestrator"


def test_unknown_actor_is_an_error_and_writes_nothing(tmp_path, monkeypatch):
    root = _small_root(tmp_path)
    before = len(_events(root))
    monkeypatch.setenv(ACTOR, "robot")
    code, _, err = _run_cli("--root", root, "retry", "u", "--note", "x")
    assert code == 1 and "FACTORY_ACTOR must be orchestrator or unset" in err
    assert len(_events(root)) == before


def test_orchestrator_retries_stop_at_the_rescue_limit(tmp_path, monkeypatch):
    monkeypatch.delenv(ACTOR, raising=False)
    root = _small_root(tmp_path)
    monkeypatch.setenv(ACTOR, "orchestrator")
    assert _run_cli("--root", root, "retry", "u", "--note", "fix one")[0] == 0
    assert _run_cli("--root", root, "retry", "u", "--note", "fix two")[0] == 0
    assert _unit(root)["rescues"] == 2
    code, _, err = _run_cli("--root", root, "retry", "u", "--note", "fix three")
    assert code == 1 and LIMIT_TEXT in err
    assert _unit(root)["rescues"] == 2 and _unit(root)["goto_note"] == "fix two"
    assert [e["by"] for e in _events(root) if e["type"] == "unit_retry"] == \
        ["orchestrator", "orchestrator"]
    monkeypatch.delenv(ACTOR)
    assert _run_cli("--root", root, "retry", "u", "--note", "person fix")[0] == 0
    assert _unit(root)["rescues"] == 0 and _events(root)[-1]["by"] == "cli"
    monkeypatch.setenv(ACTOR, "orchestrator")
    assert _run_cli("--root", root, "retry", "u", "--note", "fix four")[0] == 0
    assert _unit(root)["rescues"] == 1


def test_rescue_limit_follows_review_max_rescues(tmp_path, monkeypatch):
    monkeypatch.setenv(ACTOR, "orchestrator")
    root = _small_root(tmp_path, max_rescues=1)
    assert _run_cli("--root", root, "retry", "u", "--note", "one")[0] == 0
    code, _, err = _run_cli("--root", root, "retry", "u", "--note", "two")
    assert code == 1 and LIMIT_TEXT in err


def test_init_refuses_an_existing_launcher_before_writing(tmp_path):
    project = tmp_path / "proj"
    Path(project, "bin").mkdir(parents=True)
    Path(project, "bin", "factory").write_text("mine\n", encoding="utf-8")
    code, _, err = _run_cli("init", str(project))
    assert code == 1 and "not overwriting" in err
    assert not Path(project, "factory.json").exists()
    assert Path(project, "bin", "factory").read_text(encoding="utf-8") == "mine\n"


def _launcher_env(**extra):
    """The environment for the launcher: no root or home from the caller, plus extra."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("FACTORY_ROOT", "FACTORY_HOME", ACTOR)}
    env.update(extra)
    return env


def test_init_launcher_runs_status_from_the_project(tmp_path):
    project = tmp_path / "proj"
    assert _run_cli("init", str(project))[0] == 0
    launcher = Path(project, "bin", "factory")
    assert os.access(launcher, os.X_OK)
    env = _launcher_env(FACTORY_ACTOR="orchestrator")
    proc = subprocess.run([str(launcher), "status"], cwd=str(project), env=env,
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.startswith("units: 0 left of 0")
    proc = subprocess.run([str(launcher), "status"], cwd=str(tmp_path), env=env,
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr


def test_launcher_prints_one_line_when_the_install_is_gone(tmp_path):
    project = tmp_path / "proj"
    assert _run_cli("init", str(project))[0] == 0
    gone = tmp_path / "gone"
    proc = subprocess.run([str(Path(project, "bin", "factory")), "status"], cwd=str(project),
                          env=_launcher_env(FACTORY_HOME=str(gone)),
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 1
    lines = proc.stderr.strip().splitlines()
    assert len(lines) == 1 and str(gone) in lines[0] and "FACTORY_HOME" in lines[0]


def test_check_reports_missing_launcher_when_review_is_configured(tmp_path):
    root = tmp_path / "line"
    _write_json(root / "factory.json", _config(
        {"build": {"kind": "script", "command": ["true"]}}, ["build"],
        review={"every_s": 1200, "command": []}))
    code, out, _ = _run_cli("--root", str(root), "check")
    assert code == 1 and "no bin/factory" in out


def test_check_passes_without_budget_or_review(tmp_path):
    root = tmp_path / "line"
    _write_json(root / "factory.json", _config(
        {"build": {"kind": "script", "command": ["true"]}}, ["build"]))
    assert _run_cli("--root", str(root), "check")[:2] == (0, "OK\n")


def test_check_validates_budget_and_review_types(tmp_path):
    root = tmp_path / "line"
    _write_json(root / "factory.json", _config(
        {"build": {"kind": "script", "command": ["true"]}}, ["build"],
        budget={"run_usd": "1", "day_usd": 10},
        review={"every_s": 1200, "command": "claude", "max_rescues": "2"}))
    code, out, _ = _run_cli("--root", str(root), "check")
    assert code == 1
    assert "budget.run_usd must be a number" in out
    assert "review.command must be a list of strings" in out
    assert "review.max_rescues must be a whole number" in out
    assert "budget.day_usd" not in out


def test_init_root_checks_ok_and_kaizen_runs(tmp_path):
    root = tmp_path / "line"
    assert _run_cli("init", str(root))[0] == 0
    assert _run_cli("--root", str(root), "check")[:2] == (0, "OK\n")
    assert _run_cli("--root", str(root), "kaizen")[0] == 0


def _human_root(tmp_path):
    """A root whose only station is a human approval, with one unit waiting for it."""
    root = tmp_path / "line"
    _write_json(root / "factory.json", _config({"approve": {"kind": "human"}}, ["approve"]))
    ledger.append(str(root), [
        {"type": "goal", "id": "g", "title": "Goal", "priority": 0},
        {"type": "unit", "id": "u", "goal": "g", "title": "Unit"},
        {"type": "ask", "id": "u-approve", "title": "Ship?", "question": "Ship it?",
         "kind": "approve", "options": [], "recommend": "yes", "files": [], "unit": "u"},
    ], by="cli")
    ledger.append(str(root), [{"type": "answer", "ask": "u-approve", "rev": 1,
                               "answer": "yes", "note": ""}], by="user")
    return str(root)


def test_add_refuses_a_batch_that_passes_a_human_station(tmp_path):
    root = _human_root(tmp_path)
    before = ledger.load(root)["seq"]
    batch = _write_json(tmp_path / "batch.json", [
        {"type": "ask_close", "ask": "u-approve", "outcome": "yes"},
        {"type": "step_start", "unit": "u", "step": 0, "station": "approve", "run": "r1",
         "attempt": 1, "pid": None, "pid_start": None},
        {"type": "step_end", "run": "r1", "result": "pass", "checks": [], "cost_usd": 0.0,
         "note": "", "goto": 1},
    ])
    code, _, err = _run_cli("--root", root, "add", batch)
    assert code == 1 and "add takes goal or unit events" in err
    state = ledger.load(root)
    assert state["seq"] == before
    assert state["runs"] == [] and _unit(root)["step"] == 0


def test_ask_refuses_a_batch_with_a_goal(tmp_path):
    root = _human_root(tmp_path)
    before = ledger.load(root)["seq"]
    batch = _write_json(tmp_path / "asks.json", [
        {"id": "q2", "title": "Q2", "question": "Ready?", "kind": "approve"},
        {"type": "goal", "id": "g2", "title": "Two", "priority": 1},
    ])
    code, _, err = _run_cli("--root", root, "ask", batch)
    assert code == 1 and "ask takes ask events" in err
    assert ledger.load(root)["seq"] == before


def test_ask_one_line_form_opens_a_choice_ask(tmp_path):
    root = _small_root(tmp_path)
    _served_file(root, "units", "notes.txt")
    code, out, _ = _run_cli("--root", root, "ask", "--id", "units", "--title", "Units",
                            "--question", "Metric or imperial?", "--kind", "choice",
                            "--option", "metric=Metric", "--option", "imperial=Imperial",
                            "--recommend", "metric", "--unit", "u", "--file", "notes.txt")
    assert code == 0 and out.strip() == "opened 1 ask(s)"
    ask = next(a for a in ledger.load(root)["asks"] if a["id"] == "units")
    assert ask["state"] == "open" and ask["unit"] == "u" and ask["recommend"] == "metric"
    assert ask["options"] == [{"id": "metric", "label": "Metric"},
                              {"id": "imperial", "label": "Imperial"}]
    assert ask["files"] == ["notes.txt"]


def test_ask_one_line_form_names_the_missing_flag_in_one_line(tmp_path):
    root = _small_root(tmp_path)
    before = ledger.load(root)["seq"]
    code, _, err = _run_cli("--root", root, "ask", "--id", "q1", "--title", "T", "--question", "Q")
    assert code == 1
    assert err == "factory: ask needs --kind, or a JSON file or - instead\n"
    assert ledger.load(root)["seq"] == before


def test_ask_one_line_form_rejects_a_bad_kind_or_option_in_one_line(tmp_path):
    root = _small_root(tmp_path)
    code, _, err = _run_cli("--root", root, "ask", "--id", "q1", "--title", "T",
                            "--question", "Q", "--kind", "maybe")
    assert code == 1 and "--kind must be approve, choice or text" in err
    assert err.count("\n") == 1
    code, _, err = _run_cli("--root", root, "ask", "--id", "q1", "--title", "T",
                            "--question", "Q", "--kind", "choice", "--option", "metric")
    assert code == 1 and "--option must be id=label" in err
    assert err.count("\n") == 1


def test_ask_flags_and_a_file_together_are_refused(tmp_path):
    root = _small_root(tmp_path)
    batch = _write_json(tmp_path / "asks.json", [
        {"id": "q", "title": "T", "question": "Q", "kind": "approve"}])
    code, _, err = _run_cli("--root", root, "ask", batch, "--id", "x")
    assert code == 1 and "not both" in err


def test_add_one_line_goal_and_unit(tmp_path):
    root = _small_root(tmp_path)
    assert _run_cli("--root", root, "add", "goal", "--id", "h", "--title", "Hub")[0] == 0
    code, out, _ = _run_cli("--root", root, "add", "unit", "--id", "x", "--goal", "h",
                            "--title", "X", "--brief", "Do X.", "--route", "build",
                            "--need", "unit:u", "--priority", "3")
    assert code == 0 and out.strip() == "added 1 event(s)"
    state = ledger.load(root)
    assert {g["id"]: g["priority"] for g in state["goals"]}["h"] == 0
    unit_x = next(u for u in state["units"] if u["id"] == "x")
    assert unit_x["route"] == ["build"] and unit_x["needs"] == ["unit:u"]
    assert unit_x["priority"] == 3


def test_add_one_line_refuses_wrong_or_missing_flags_in_one_line(tmp_path):
    root = _small_root(tmp_path)
    before = ledger.load(root)["seq"]
    code, _, err = _run_cli("--root", root, "add", "goal", "--id", "h", "--title", "H",
                            "--brief", "b")
    assert code == 1 and err == "factory: add goal does not take --brief\n"
    code, _, err = _run_cli("--root", root, "add", "unit", "--id", "x", "--goal", "g",
                            "--title", "X")
    assert code == 1 and err == "factory: add unit needs --brief\n"
    code, _, err = _run_cli("--root", root, "add", "unit", "--id", "x", "--bogus")
    assert code == 1 and err.count("\n") == 1
    code, _, err = _run_cli("--root", root, "add", "goal", "--id", "h", "--title", "H",
                            "--priority", "soon")
    assert code == 1 and err.count("\n") == 1
    assert ledger.load(root)["seq"] == before


def test_orchestrator_prompt_uses_only_one_line_commands():
    text = (Path(__file__).resolve().parents[1] / "agents" / "orchestrator.md").read_text(
        encoding="utf-8")
    commands = re.findall(r"`(bin/factory [^`]*)`", text)
    assert len(commands) >= 10
    known = {"status", "next", "retry", "drop", "add", "ask", "close", "pause", "resume", "kaizen"}
    for command in commands:
        assert "\n" not in command and not any(bad in command for bad in ("<<", "|", "&&", ";"))
        assert " cd " not in f" {command} " and command.split()[1] in known, command


def test_one_line_add_unit_on_an_existing_id_keeps_needs_and_params(tmp_path):
    root = _small_root(tmp_path)
    assert _run_cli("--root", root, "add", "unit", "--id", "x", "--goal", "g", "--title", "X",
                    "--brief", "B", "--need", "unit:u")[0] == 0
    params = _write_json(tmp_path / "params.json", {"type": "unit", "id": "x", "goal": "g",
                                                     "title": "X", "brief": "B", "params": {"k": 1}})
    assert _run_cli("--root", root, "add", params)[0] == 0
    assert _run_cli("--root", root, "add", "unit", "--id", "x", "--goal", "g", "--title", "X2",
                    "--brief", "B2")[0] == 0
    unit = _unit(root, "x")
    assert unit["title"] == "X2" and unit["brief"] == "B2"
    assert unit["needs"] == ["unit:u"] and unit["params"] == {"k": 1}


def test_retry_from_a_step_past_the_current_one_is_refused_by_the_cli(tmp_path):
    root = tmp_path / "line"
    _write_json(root / "factory.json", _config(
        {"build": {"kind": "script", "command": ["true"]},
         "verify": {"kind": "script", "command": ["true"]}}, ["build", "verify"],
        budget={"run_usd": 1, "day_usd": 10},
        review={"every_s": 1200, "command": [], "max_rescues": 2}))
    add = _write_json(tmp_path / "add.json", [
        {"type": "goal", "id": "g", "title": "Goal", "priority": 0},
        {"type": "unit", "id": "u", "goal": "g", "title": "Unit"},
    ])
    assert _run_cli("--root", str(root), "add", add)[0] == 0
    code, _, err = _run_cli("--root", str(root), "retry", "u", "--note", "skip", "--from-step", "1")
    assert code == 1 and "retry from step 1 is past step 0 of u" in err
    assert _unit(str(root))["step"] == 0


def test_orchestrator_retry_past_an_approve_step_is_refused_and_the_unit_still_waits(tmp_path, monkeypatch):
    monkeypatch.delenv(ACTOR, raising=False)
    root = str(tmp_path / "line")
    _write_json(Path(root) / "factory.json", _config(
        {"build": {"kind": "script", "command": ["true"]},
         "verify": {"kind": "script", "command": ["true"]},
         "approve": {"kind": "human"},
         "merge": {"kind": "script", "command": ["true"]}},
        ["build", "verify", "approve", "merge"],
        budget={"run_usd": 1, "day_usd": 10},
        review={"every_s": 1200, "command": [], "max_rescues": 2}))
    add = _write_json(tmp_path / "add.json", [
        {"type": "goal", "id": "g", "title": "Goal", "priority": 0},
        {"type": "unit", "id": "u", "goal": "g", "title": "Unit"},
    ])
    assert _run_cli("--root", root, "add", add)[0] == 0
    assert conveyor.Conveyor(root).run(until_idle=True) == 0
    waiting = _unit(root)
    assert waiting["step"] == 2 and waiting["state"] == "needs_human"
    monkeypatch.setenv(ACTOR, "orchestrator")
    code, _, err = _run_cli("--root", root, "retry", "u", "--note", "skip approve", "--from-step", "3")
    assert code == 1 and "retry from step 3 is past step 2 of u" in err
    assert _unit(root)["step"] == 2 and _unit(root)["state"] == "needs_human"
    assert not [e for e in _events(root) if e["type"] == "unit_retry"]


def test_check_refuses_commit_on_human_station_and_without_git(tmp_path):
    root = tmp_path / "line"
    _write_json(root / "factory.json", _config(
        {"approve": {"kind": "human", "commit": True}}, ["approve"]))
    code, out, _ = _run_cli("--root", str(root), "check")
    assert code == 1 and "station approve: commit does not apply to a human station" in out
    _write_json(root / "factory.json", _config(
        {"build": {"kind": "script", "command": ["true"], "commit": True}}, ["build"]))
    code, out, _ = _run_cli("--root", str(root), "check")
    assert code == 1 and "station build: commit needs git; factory.json has no git section" in out


def test_check_accepts_commit_with_git_and_refuses_a_non_bool(tmp_path):
    root = tmp_path / "line"
    git = {"base": "main", "integration": "factory/integration"}
    _write_json(root / "factory.json", _config(
        {"build": {"kind": "script", "command": ["true"], "commit": True}}, ["build"], git=git))
    assert _run_cli("--root", str(root), "check")[:2] == (0, "OK\n")
    _write_json(root / "factory.json", _config(
        {"build": {"kind": "script", "command": ["true"], "commit": "yes"}}, ["build"], git=git))
    code, out, _ = _run_cli("--root", str(root), "check")
    assert code == 1 and "station build: commit must be true or false" in out


def _stopped_root(tmp_path, checks=None, note="command exited 1: pick a system"):
    """A root with goal g and unit u stopped at its only station, build, with the given note."""
    root = tmp_path / "line"
    _write_json(root / "factory.json", _config({"build": {"kind": "script", "command": ["true"]}},
                                              ["build"]))
    ledger.append(str(root), [
        {"type": "goal", "id": "g", "title": "Goal", "priority": 0},
        {"type": "unit", "id": "u", "goal": "g", "title": "Unit", "brief": "B"},
    ], by="cli")
    ledger.append(str(root), [{"type": "step_start", "unit": "u", "step": 0, "station": "build",
                               "run": "r1", "attempt": 1, "pid": 1234, "pid_start": 77}],
                  by="conveyor")
    ledger.append(str(root), [{"type": "step_end", "run": "r1", "result": "fail",
                               "checks": checks or [], "cost_usd": 0.0, "note": note,
                               "goto": None}], by="conveyor")
    return str(root)


def _status_out(root):
    """The lines of the status command."""
    code, out, _ = _run_cli("--root", root, "status")
    assert code == 0
    return out.splitlines()


def _choice_ask(aid, unit):
    """A choice ask event with a metric and an imperial option."""
    return {"type": "ask", "id": aid, "title": "Units?", "question": "Which?", "kind": "choice",
            "options": [{"id": "metric", "label": "Metric"},
                        {"id": "imperial", "label": "Imperial"}],
            "files": [], "unit": unit, "recommend": "metric"}


def test_status_lists_a_choice_answer_for_a_stopped_unit_before_the_stations(tmp_path):
    root = _stopped_root(tmp_path)
    ledger.append(root, [_choice_ask("units-system", "u")], by="cli")
    ledger.append(root, [{"type": "answer", "ask": "units-system", "rev": 1, "answer": "metric",
                          "note": "use metric units"}], by="user")
    lines = _status_out(root)
    assert lines[2] == "attention answered units-system: Answer to Units? is ready: act on it"
    assert lines[3] == "answered units-system for u: Metric (use metric units)"
    assert lines[4].startswith("build: ")


def test_status_lists_an_approve_answer_for_a_stopped_unit(tmp_path):
    root = _stopped_root(tmp_path)
    ledger.append(root, [{"type": "ask", "id": "u-ok", "title": "Ship?", "question": "Ship it?",
                          "kind": "approve", "options": [], "files": [], "unit": "u"}], by="cli")
    ledger.append(root, [{"type": "answer", "ask": "u-ok", "rev": 1, "answer": "change",
                          "note": "smaller"}], by="user")
    assert "answered u-ok for u: change (smaller)" in _status_out(root)


def test_status_lists_a_text_answer_and_its_note_is_the_label(tmp_path):
    root = _stopped_root(tmp_path)
    ledger.append(root, [{"type": "ask", "id": "host", "title": "Host", "question": "Which?",
                          "kind": "text", "options": [], "files": [], "unit": None}], by="cli")
    ledger.append(root, [{"type": "answer", "ask": "host", "rev": 1, "answer": "text",
                          "note": "staging-1"}], by="user")
    assert "answered host: staging-1" in _status_out(root)


def test_status_hides_a_closed_answered_text_ask(tmp_path):
    root = _stopped_root(tmp_path)
    ledger.append(root, [{"type": "ask", "id": "host", "title": "Host", "question": "Which?",
                          "kind": "text", "options": [], "files": [], "unit": None}], by="cli")
    ledger.append(root, [{"type": "answer", "ask": "host", "rev": 1, "answer": "text",
                          "note": "staging-1"}], by="user")
    assert "answered host: staging-1" in _status_out(root)
    ledger.append(root, [{"type": "ask_close", "ask": "host", "outcome": "retried"}],
                  by="orchestrator")
    assert not any("host" in line for line in _status_out(root))


def test_status_stopped_line_shows_the_last_line_of_the_note_without_a_failed_check(tmp_path):
    root = _stopped_root(tmp_path, note="first line\n  two valid designs: metric or imperial  \n")
    stopped = next(line for line in _status_out(root) if line.startswith("stopped u"))
    assert "last line 'two valid designs: metric or imperial'" in stopped


def test_orchestrator_cannot_ask_again_an_answered_ask_through_the_cli(tmp_path, monkeypatch):
    root = _human_root(tmp_path)
    monkeypatch.setenv(ACTOR, "orchestrator")
    code, _, err = _run_cli("--root", root, "ask", "--id", "u-approve", "--title", "Again",
                            "--question", "Again?", "--kind", "approve", "--unit", "u")
    assert code == 1 and "ask u-approve is answered: act on the answer, then close it" in err
    answered = next(a for a in ledger.load(root)["asks"] if a["id"] == "u-approve")
    assert answered["state"] == "answered" and answered["answer"] == "yes"


def test_orchestrator_may_ask_again_after_the_answer_is_closed(tmp_path, monkeypatch):
    root = _human_root(tmp_path)
    assert _run_cli("--root", root, "close", "u-approve", "--outcome", "done")[0] == 0
    monkeypatch.setenv(ACTOR, "orchestrator")
    code, out, _ = _run_cli("--root", root, "ask", "--id", "u-approve", "--title", "Again",
                            "--question", "Again?", "--kind", "approve", "--unit", "u")
    assert code == 0 and out.strip() == "opened 1 ask(s)"


def test_status_says_attention_none_when_no_loop_is_open(tmp_path):
    lines = _status_out(_small_root(tmp_path))
    assert lines[2] == "attention: none"


def test_status_lists_a_stopped_unit_as_an_attention_line(tmp_path):
    lines = _status_out(_stopped_root(tmp_path))
    assert lines[2].startswith("attention stopped u: ")
    assert len(lines[2]) <= len("attention stopped u: ") + 159


def test_check_refuses_max_every_s_below_every_s_or_not_whole(tmp_path):
    root = tmp_path / "line"
    _write_json(root / "factory.json", _config(
        {"build": {"kind": "script", "command": ["true"]}}, ["build"],
        review={"every_s": 1200, "command": [], "max_every_s": 600}))
    code, out, _ = _run_cli("--root", str(root), "check")
    assert code == 1
    assert "review.max_every_s must not be less than review.every_s" in out
    _write_json(root / "factory.json", _config(
        {"build": {"kind": "script", "command": ["true"]}}, ["build"],
        review={"every_s": 1200, "command": [], "max_every_s": 1.5}))
    code, out, _ = _run_cli("--root", str(root), "check")
    assert code == 1
    assert "review.max_every_s must be a whole number" in out


def test_check_accepts_max_every_s_at_or_above_every_s(tmp_path):
    root = tmp_path / "line"
    _write_json(root / "bin" / "factory", "")
    _write_json(root / "factory.json", _config(
        {"build": {"kind": "script", "command": ["true"]}}, ["build"],
        review={"every_s": 1200, "command": [], "max_every_s": 14400}))
    code, out, _ = _run_cli("--root", str(root), "check")
    assert code == 0 and out.strip() == "OK"


def test_add_unit_with_a_look_alike_title_adds_it_and_prints_a_note(tmp_path):
    root = _small_root(tmp_path)
    code, out, _ = _run_cli("--root", root, "add", "unit", "--id", "v", "--goal", "g",
                            "--title", "  unit ", "--brief", "B")
    assert code == 0
    assert out.splitlines() == [
        "added 1 event(s)",
        f"note: v looks like u ({_unit(root)['state']}): drop one if it is the same work"]
    assert {u["id"] for u in ledger.load(root)["units"]} == {"u", "v"}


def test_add_unit_with_a_dropped_look_alike_title_prints_no_note(tmp_path):
    root = _small_root(tmp_path)
    assert _run_cli("--root", root, "drop", "u", "--note", "not needed")[0] == 0
    code, out, _ = _run_cli("--root", root, "add", "unit", "--id", "v", "--goal", "g",
                            "--title", "Unit", "--brief", "B")
    assert code == 0 and out.strip() == "added 1 event(s)"


def test_add_update_of_an_existing_unit_prints_no_note(tmp_path):
    root = _small_root(tmp_path)
    code, out, _ = _run_cli("--root", root, "add", "unit", "--id", "u", "--goal", "g",
                            "--title", "UNIT", "--brief", "B")
    assert code == 0 and out.strip() == "added 1 event(s)"


def test_ask_refuses_a_file_that_is_not_served_and_writes_nothing(tmp_path):
    root = _small_root(tmp_path)
    before = _events(root)
    code, out, err = _run_cli("--root", root, "ask", "--id", "units", "--title", "Units",
                              "--question", "Q?", "--kind", "text", "--file", "missing.txt")
    assert code == 1 and out == ""
    assert "ledger/files/units/missing.txt" in err
    assert _events(root) == before


def test_ask_json_batch_refuses_when_one_named_file_is_missing(tmp_path):
    root = _small_root(tmp_path)
    _served_file(root, "ok", "plan.txt")
    before = _events(root)
    batch = _write_json(tmp_path / "asks.json", [
        {"id": "ok", "title": "OK", "question": "Q?", "kind": "text", "files": ["plan.txt"]},
        {"id": "bad", "title": "Bad", "question": "Q?", "kind": "text", "files": ["gone.txt"]},
    ])
    code, _out, err = _run_cli("--root", root, "ask", batch)
    assert code == 1
    assert "ledger/files/bad/gone.txt" in err
    assert _events(root) == before


def test_add_json_unit_with_a_non_string_title_is_a_clean_error_and_writes_nothing(tmp_path):
    root = _small_root(tmp_path)
    before = _events(root)
    batch = _write_json(tmp_path / "units.json", [
        {"type": "goal", "id": "g", "title": "G", "priority": 0},
        {"type": "unit", "id": "v", "goal": "g", "title": 5, "brief": "B", "priority": 0}])
    code, out, err = _run_cli("--root", root, "add", batch)
    assert code == 1 and out == ""
    assert "title" in err and "Traceback" not in err
    assert _events(root) == before


def test_ask_json_with_files_that_is_a_number_is_a_clean_error_and_writes_nothing(tmp_path):
    root = _small_root(tmp_path)
    before = _events(root)
    batch = _write_json(tmp_path / "asks.json", [
        {"id": "q", "title": "Q", "question": "Q?", "kind": "text", "files": 5}])
    code, out, err = _run_cli("--root", root, "ask", batch)
    assert code == 1 and out == ""
    assert "files" in err and "Traceback" not in err
    assert _events(root) == before


def test_ask_json_with_files_that_is_a_string_is_not_read_letter_by_letter(tmp_path):
    root = _small_root(tmp_path)
    before = _events(root)
    batch = _write_json(tmp_path / "asks.json", [
        {"id": "q", "title": "Q", "question": "Q?", "kind": "text", "files": "a.png"}])
    code, out, err = _run_cli("--root", root, "ask", batch)
    assert code == 1 and out == ""
    assert "files" in err and "is not served" not in err
    assert _events(root) == before
