"""Joins between real modules that had mismatched shapes: cli, conveyor, runner, server, metrics."""

import gc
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

import pytest

from factory import cli, conveyor, ledger, runner, server
from test_conveyor import (PY, add_unit, git, git_repo, make_root, of_type, run_idle,
                           unit_of, wait_for, _alive, py, FAIL, PASS)

REPO = Path(__file__).resolve().parent.parent


def _run_cli(*args):
    """Run the command line in-process; return (exit code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(list(args))
    return code, out.getvalue(), err.getvalue()


def _new_root(tmp_path):
    """A root made by factory init, so it has the real template and an empty ledger."""
    root = tmp_path / "line"
    assert _run_cli("init", str(root))[0] == 0
    return str(root)


def _get_json(port, path):
    """GET a path from the local server and decode the JSON body."""
    import urllib.request

    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
        return json.loads(resp.read())


def _wait_for(check, seconds=10.0):
    """Poll check() until it returns a truthy value; return that value or None."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    return None


def test_kaizen_prints_metrics_text_and_exits_zero(tmp_path):
    root = _new_root(tmp_path)
    code, out, err = _run_cli("--root", root, "kaizen")
    assert code == 0, err
    assert out.startswith("Bottleneck:")
    assert "Cost today:" in out


def test_heartbeat_is_iso_utc_and_conveyor_alive_follows_it(tmp_path):
    root = _new_root(tmp_path)
    line = conveyor.Conveyor(root)
    worker = threading.Thread(target=line.run, daemon=True)
    worker.start()
    httpd = server.make_server(root, 0)
    serving = threading.Thread(target=httpd.serve_forever, daemon=True)
    serving.start()
    try:
        beat = Path(root, "run", "conveyor.json")
        assert _wait_for(beat.is_file), "the conveyor never wrote its heartbeat"
        stamp = json.loads(beat.read_text(encoding="utf-8"))["ts"]
        assert isinstance(stamp, str) and stamp.endswith("Z")
        assert _wait_for(lambda: _get_json(httpd.server_port, "/api/state")["conveyor_alive"])
    finally:
        line.stopping = True
        worker.join(30)
    assert not beat.exists()
    assert _get_json(httpd.server_port, "/api/state")["conveyor_alive"] is False
    httpd.shutdown()
    httpd.server_close()


def test_closed_pipe_is_closed_without_a_later_warning():
    code = (
        "import gc, subprocess, sys\n"
        "from factory import runner\n"
        "p = subprocess.Popen([sys.executable, '-c', 'pass'], stdin=subprocess.PIPE, text=True)\n"
        "p.wait()\n"
        "runner._feed(p.stdin, 'x' * (1 << 20))\n"
        "assert p.stdin.closed\n"
        "del p\n"
        "gc.collect()\n"
    )
    done = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True,
                          text=True, timeout=20)
    assert done.returncode == 0, done.stderr
    assert done.stderr == ""


def test_check_warns_when_on_fail_has_no_retries(tmp_path):
    root = tmp_path / "warn"
    root.mkdir()
    check = {"name": "t", "command": [sys.executable, "-c", "pass"]}
    config = {
        "name": "warn", "port": 8990, "git": None,
        "stations": {
            "build": {"kind": "script", "checks": [check]},
            "verify": {"kind": "script", "checks": [check], "on_fail": "build", "retries": 0},
        },
        "default_route": ["build", "verify"],
    }
    (root / "factory.json").write_text(json.dumps(config), encoding="utf-8")
    code, out, _ = _run_cli("--root", str(root), "check")
    assert code == 0
    assert "warning: station verify has on_fail but retries 0" in out
    assert out.endswith("OK\n")


def test_repo_template_checks_ok_and_retries_allow_on_fail(tmp_path):
    root = _new_root(tmp_path)
    code, out, _ = _run_cli("--root", root, "check")
    assert (code, out) == (0, "OK\n")
    config = json.loads((REPO / "factory.json").read_text(encoding="utf-8"))
    for sid in ("verify", "merge"):
        assert config["stations"][sid]["retries"] >= 1
        assert config["stations"][sid]["on_fail"] == "build"
    assert "Leave out `route`" in (REPO / "agents" / "orchestrator.md").read_text(encoding="utf-8")
    assert '"route"' not in (REPO / "agents" / "orchestrator.md").read_text(encoding="utf-8")


WRITE_UNIT = (
    "import os, pathlib\n"
    "name = os.environ['FACTORY_UNIT']\n"
    "pathlib.Path(name + '.txt').write_text('done\\n')\n"
    "if name in ('hang', 'bad'):\n"
    "    pathlib.Path('HANG').write_text('x\\n')\n"
)


def _hold_check(marker, pid_file):
    """A merge check that sleeps 60 s while HANG is in the integration tree, once per marker."""
    return (
        "import os, pathlib, sys, time\n"
        "if not pathlib.Path('HANG').exists() or pathlib.Path(%r).exists():\n"
        "    sys.exit(0)\n"
        "pathlib.Path(%r).touch()\n"
        "pathlib.Path(%r).write_text(str(os.getpid()))\n"
        "time.sleep(60)\n" % (str(marker), str(marker), str(pid_file))
    )


def _git_factory(tmp_path, hold_code, timeout_s=1800, merge_retries=0):
    """A git-backed root whose merge station runs hold_code as its only check."""
    root_path = tmp_path / "factory"
    git_repo(root_path)
    stations = {
        "write": {"kind": "agent", "command": py(WRITE_UNIT), "prompt": "agents/write.md",
                  "must_change": True},
        "merge": {"kind": "script", "builtin": "merge", "retries": merge_retries,
                  "timeout_s": timeout_s, "checks": [{"name": "hold", "command": py(hold_code)}]},
    }
    root = make_root(tmp_path, stations, ["write", "merge"],
                     git={"base": "main", "integration": "integration"})
    git(root_path, "add", "factory.json", "agents")
    git(root_path, "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm",
        "config")
    return root, root_path


def test_hanging_merge_check_fails_at_timeout_and_next_unit_merges(tmp_path):
    marker = tmp_path / "held-once"
    root, root_path = _git_factory(tmp_path, _hold_check(marker, tmp_path / "pid"), timeout_s=2)
    add_unit(root, "hang")
    add_unit(root, "next")
    run_idle(root)
    assert unit_of(root, "hang")["state"] == "stopped"
    assert unit_of(root, "next")["state"] == "done"
    assert git(root_path, "show", "integration:next.txt") == "done"
    assert "HANG" not in git(root_path, "ls-tree", "--name-only", "integration").split()
    merges = [e for e in of_type(root, "step_end", "hang") if e["result"] == "fail"]
    assert merges and merges[0]["checks"][0]["name"] == "hold" and not merges[0]["checks"][0]["ok"]
    assert merges[0]["checks"][0]["seconds"] < 20


@pytest.mark.parametrize("how", ["sigterm", "kill9"])
def test_conveyor_stopped_during_merge_check_leaves_integration_alone(tmp_path, how):
    marker = tmp_path / "held-once"
    pid_file = tmp_path / "check.pid"
    root, root_path = _git_factory(tmp_path, _hold_check(marker, pid_file))
    add_unit(root, "bad")
    base_sha = git(root_path, "rev-parse", "main")
    code = "import sys; from factory import conveyor; sys.exit(conveyor.Conveyor(sys.argv[1]).run())"
    proc = subprocess.Popen([PY, "-c", code, root], cwd=REPO)
    try:
        assert wait_for(pid_file.exists, 20), "the merge check never started"
        child = int(pid_file.read_text(encoding="utf-8"))
        if how == "sigterm":
            proc.send_signal(signal.SIGTERM)
            assert proc.wait(15) == 0
            assert wait_for(lambda: not _alive(child), 5), "a merge check is still running"
        else:
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(10)
            assert _alive(child)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert git(root_path, "rev-parse", "integration") == base_sha
    run_idle(root)
    assert wait_for(lambda: not _alive(child), 5), "the orphaned merge check was not killed"
    assert "lost" in [e["result"] for e in of_type(root, "step_end", "bad")]
    assert unit_of(root, "bad")["state"] == "done"


def test_late_yes_after_retry_does_not_pass(tmp_path):
    root = make_root(tmp_path, {"review": {"kind": "human"}}, ["review"])
    add_unit(root, "a", ["review"])
    run_idle(root)
    assert unit_of(root, "a")["state"] == "needs_human"
    ledger.append(root, [{"type": "unit_retry", "id": "a", "note": "again", "from_step": None}],
                  by="cli")
    run_idle(root)
    assert unit_of(root, "a")["state"] == "needs_human"
    current = [a for a in ledger.load(root)["asks"] if a["id"] == "a-review"][-1]
    assert current["rev"] > 1
    with pytest.raises(ledger.LedgerError):
        ledger.append(root, [{"type": "answer", "ask": "a-review", "rev": 1, "answer": "yes",
                              "note": ""}], by="user")
    run_idle(root)
    assert unit_of(root, "a")["state"] == "needs_human"
    assert not [e for e in of_type(root, "step_end", "a") if e["result"] == "pass"]
    ledger.append(root, [{"type": "answer", "ask": "a-review", "rev": current["rev"],
                          "answer": "yes", "note": ""}], by="user")
    run_idle(root)
    assert unit_of(root, "a")["state"] == "done"


REVIEW_RETRY = (
    "import os, subprocess, sys\n"
    "sys.stdin.read()\n"
    "root = os.environ['FACTORY_ROOT']\n"
    "with open(os.path.join(root, 'reviews.txt'), 'a') as handle:\n"
    "    handle.write('review\\n')\n"
    "done = subprocess.run([os.path.join(root, 'bin', 'factory'), 'retry', 'a', '--note', 'again'],\n"
    "                      capture_output=True, text=True)\n"
    "print('REVIEW: retry exit ' + str(done.returncode))\n"
)


def test_stopped_unit_is_retried_by_orchestrator_until_the_rescue_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(conveyor, "REVIEW_GAP_S", 0)
    stations = {"bad": {"kind": "script", "command": py(FAIL), "retries": 0}}
    root = make_root(tmp_path, stations, ["bad"], review={"every_s": 1200, "command": py(REVIEW_RETRY), "max_rescues": 2})
    launcher = Path(root, "bin", "factory")
    launcher.parent.mkdir()
    launcher.write_text(cli.launcher_text(REPO), encoding="utf-8")
    launcher.chmod(0o755)
    add_unit(root, "a")
    run_idle(root)
    assert len(of_type(root, "review")) == 3
    retries = [e for e in of_type(root, "unit_retry") if e["by"] == "orchestrator"]
    assert len(retries) == 2
    assert Path(root, "reviews.txt").read_text(encoding="utf-8").count("review") == 3
    assert unit_of(root, "a")["state"] == "stopped"
