"""Joins between real modules that had mismatched shapes: cli, conveyor, runner, server, metrics."""

import gc
import io
import json
import subprocess
import sys
import threading
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from factory import cli, conveyor, runner, server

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
