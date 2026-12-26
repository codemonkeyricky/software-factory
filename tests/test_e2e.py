"""End to end: the demo line, its dashboard over HTTP, and an answer that starts a unit."""

import json
import threading
import time
import urllib.request

from factory import cli, conveyor, server

FREE_UNITS = {"door-left", "door-right", "hood", "roof", "seat-left", "seat-right",
              "dashboard", "mirrors"}
DEADLINE_S = 22.0


def _get_state(port):
    """The dashboard's state feed as a dict."""
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=5) as resp:
        return json.loads(resp.read())


def _post_answer(port, body):
    """POST an answer to the dashboard; return the HTTP status."""
    data = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/answer", data=data, method="POST",
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=5) as resp:
        return resp.status


def _units(payload):
    """Unit states by id."""
    return {u["id"]: u for u in payload["state"]["units"]}


def _wait(port, check, until):
    """Poll the state until check(payload) is true or the clock passes until; return the payload."""
    while time.monotonic() < until:
        payload = _get_state(port)
        if check(payload):
            return payload
        time.sleep(0.1)
    return None


def test_demo_runs_free_units_stops_one_then_answer_finishes_the_rest(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DEMO_SPEED", "0.2")
    start = time.monotonic()
    until = start + DEADLINE_S
    root = cli.demo_folder(parent=tmp_path)
    line = conveyor.Conveyor(root)
    worker = threading.Thread(target=line.run, daemon=True)
    httpd = server.make_server(root, 0)
    port = httpd.server_port
    serving = threading.Thread(target=httpd.serve_forever, daemon=True)
    serving.start()
    worker.start()
    try:
        # The eight free units finish, the failing one stops, and the approval waits.
        payload = _wait(port, lambda p: all(_units(p)[u]["state"] == "done" for u in FREE_UNITS)
                        and _units(p)["trunk"]["state"] == "stopped"
                        and any(a["id"] == "windscreen-approve" and a["state"] == "open"
                                for a in p["state"]["asks"]), until)
        assert payload is not None, "free units, stopped unit or approval ask not reached"
        units = _units(payload)
        assert units["hood-latch"]["state"] == "blocked"
        assert units["seat-cover"]["state"] == "blocked"
        assert units["windscreen"]["state"] == "needs_human"

        ask = next(a for a in payload["state"]["asks"] if a["id"] == "windscreen-approve")
        assert _post_answer(port, {"ask": ask["id"], "rev": ask["rev"], "answer": "yes",
                                      "note": ""}) == 200
        answered_at = time.monotonic()
        started = _wait(port, lambda p: _units(p)["windscreen"]["state"] == "working", answered_at + 5)
        assert started is not None, "windscreen did not start within 5 s of the answer"

        # The approved unit and the unit that waits on it finish.
        done = _wait(port, lambda p: _units(p)["windscreen"]["state"] == "done"
                     and _units(p)["seat-cover"]["state"] == "done", until)
        assert done is not None, "windscreen or seat-cover did not finish"
    finally:
        line.stopping = True
        worker.join(30)
        httpd.shutdown()
        httpd.server_close()
    assert time.monotonic() - start < 25
