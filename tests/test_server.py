"""Tests for factory/server.py: a real server on port 0 with a temporary root."""

import http.client
import json
import os
import threading
from datetime import datetime, timezone

import pytest

from factory import ledger, server
from factory.server import make_server, serve

CONFIG = {
    "name": "test-factory",
    "port": 8990,
    "stations": {
        "build": {"kind": "script", "command": ["make", "secret-token"], "wip": 2, "retries": 1},
        "ship": {"kind": "human", "wip": 1, "retries": 0},
    },
    "default_route": ["build", "ship"],
    "budget": {"run_usd": 1, "day_usd": 10},
    "review": {"every_s": 1200, "command": ["claude", "secret-token"], "max_rescues": 2},
}


def seed(root):
    """Write an approve ask that names three preview files, one of them a symlink out."""
    outside = root.parent / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    folder = root / "ledger" / "files" / "ask1"
    folder.mkdir(parents=True)
    (folder / "plan.txt").write_text("plan", encoding="utf-8")
    (folder / "pic.png").write_bytes(b"\x89PNG")
    (folder / "bad.exe").write_bytes(b"MZ")
    (folder / "link.txt").symlink_to(outside)
    ledger.append(root, [
        {"type": "goal", "id": "g1", "title": "Goal", "priority": 1},
        {"type": "ask", "id": "ask1", "title": "Check", "question": "Ship it?",
         "kind": "approve", "files": ["plan.txt", "pic.png", "bad.exe", "link.txt"]},
    ], by="conveyor")


@pytest.fixture
def root(tmp_path):
    base = tmp_path / "root"
    base.mkdir()
    (base / "factory.json").write_text(json.dumps(CONFIG), encoding="utf-8")
    return base


@pytest.fixture
def running(root):
    seed(root)
    srv = make_server(root, 0)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()
    thread.join(5)


def send(port, method, path, body=None, headers=None):
    """Send one raw request and return (status, headers, body bytes)."""
    data = None if body is None else (body if isinstance(body, bytes) else body.encode("utf-8"))
    head = {"Host": f"127.0.0.1:{port}"}
    if data is not None:
        head["Content-Length"] = str(len(data))
    head.update(headers or {})
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
    for name, value in head.items():
        conn.putheader(name, value)
    conn.endheaders(data)
    resp = conn.getresponse()
    payload = resp.read()
    conn.close()
    return resp.status, resp.headers, payload


def answer(port, fields, headers=None):
    """POST an answer with JSON fields and return the status."""
    text = fields if isinstance(fields, str) else json.dumps(fields)
    head = {"Content-Type": "application/json"}
    head.update(headers or {})
    return send(port, "POST", "/api/answer", text, head)[0]


def test_state_keys_and_config_shape(running):
    status, _, body = send(running.server_port, "GET", "/api/state")
    data = json.loads(body)
    assert status == 200
    assert set(data) == {"state", "metrics", "config", "can_answer", "conveyor_alive", "attention"}
    assert set(data["config"]) == {"name", "stations", "default_route", "budget", "review"}
    assert set(data["config"]["stations"]["build"]) == {"kind", "wip", "retries"}
    assert data["can_answer"] is True
    assert data["conveyor_alive"] is False


def test_config_leaks_no_command(running):
    _, _, body = send(running.server_port, "GET", "/api/state")
    assert b"secret-token" not in body
    assert b"command" not in body
    assert set(json.loads(body)["config"]["review"]) == {"max_rescues"}


def test_answer_lands_by_user(running, root):
    status = answer(running.server_port, {"ask": "ask1", "rev": 1, "answer": "yes", "note": ""})
    assert status == 200
    last = json.loads(ledger.ledger_file(root).read_text().splitlines()[-1])
    assert last["type"] == "answer" and last["by"] == "user"
    _, _, body = send(running.server_port, "GET", "/api/state")
    ask = next(a for a in json.loads(body)["state"]["asks"] if a["id"] == "ask1")
    assert ask["state"] == "answered"


def test_second_answer_before_close_is_allowed(running, root):
    port = running.server_port
    assert answer(port, {"ask": "ask1", "rev": 1, "answer": "yes", "note": ""}) == 200
    assert answer(port, {"ask": "ask1", "rev": 1, "answer": "change", "note": "again"}) == 200
    assert ledger.load(root)["error"] is None


@pytest.mark.parametrize("fields", [
    {"ask": "ask1", "rev": 9, "answer": "yes", "note": ""},
    {"ask": "nope", "rev": 1, "answer": "yes", "note": ""},
    {"ask": "ask1", "rev": 1, "answer": "change", "note": "  "},
    {"ask": "ask1", "rev": 1, "answer": "maybe", "note": ""},
    ["not", "an", "object"],
    "{broken json",
])
def test_bad_answers_get_400(running, fields):
    assert answer(running.server_port, fields) == 400


def test_answer_error_body_names_the_problem(running):
    status, _, body = send(running.server_port, "POST", "/api/answer", "{broken json",
                           {"Content-Type": "application/json"})
    assert status == 400
    assert "error" in json.loads(body)


def test_answer_needs_json_content_type(running):
    status = send(running.server_port, "POST", "/api/answer",
                  json.dumps({"ask": "ask1", "rev": 1, "answer": "yes", "note": ""}),
                  {"Content-Type": "text/plain"})[0]
    assert status == 400


@pytest.mark.parametrize("headers", [
    {"Host": "evil.example:1"},
    {"Host": "127.0.0.1"},
    {"Origin": "http://evil.example"},
])
def test_answer_wrong_host_or_origin_gets_403(running, headers):
    assert answer(running.server_port, {"ask": "ask1", "rev": 1, "answer": "yes", "note": ""},
                  headers) == 403


def test_answer_origin_of_this_server_is_allowed(running):
    port = running.server_port
    status = answer(port, {"ask": "ask1", "rev": 1, "answer": "yes", "note": ""},
                     {"Origin": f"http://localhost:{port}"})
    assert status == 200


def test_answer_body_over_16_kb_gets_413(running):
    big = json.dumps({"ask": "ask1", "rev": 1, "answer": "text", "note": "x" * 17000})
    assert answer(running.server_port, big) == 413


def test_bad_content_length_gets_400_and_server_lives(running):
    port = running.server_port
    status = send(port, "POST", "/api/answer", None,
                  {"Content-Type": "application/json", "Content-Length": "many"})[0]
    assert status == 400
    assert send(port, "GET", "/api/state")[0] == 200


@pytest.mark.parametrize("host", ["evil.example:%d", "127.0.0.1", "localhost", "192.0.2.1:%d"])
def test_get_wrong_host_gets_403(running, host):
    port = running.server_port
    head = {"Host": host % port if "%d" in host else host}
    assert send(port, "GET", "/api/state", None, head)[0] == 403


def test_page_is_served_with_csp_and_no_store(running, tmp_path, monkeypatch):
    page = tmp_path / "index.html"
    page.write_text("<html></html>", encoding="utf-8")
    monkeypatch.setattr(server, "WEB_PAGE", page)
    status, headers, body = send(running.server_port, "GET", "/")
    assert status == 200 and body == b"<html></html>"
    assert headers["Content-Security-Policy"].startswith("default-src 'self'")
    assert "img-src 'self' data:" in headers["Content-Security-Policy"]
    assert headers["Cache-Control"] == "no-store"


def test_missing_page_gets_500(running, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "WEB_PAGE", tmp_path / "missing.html")
    status, headers, body = send(running.server_port, "GET", "/")
    assert status == 500
    assert headers["Content-Type"].startswith("text/plain")


def test_preview_of_a_named_file_is_served(running):
    status, headers, body = send(running.server_port, "GET", "/files/ask1/plan.txt")
    assert status == 200 and body == b"plan"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize("path", [
    "/files/ask1/..",
    "/files/ask1/%2e%2e",
    "/files/ask1/%2e%2e%2foutside.txt",
    "/files/ask1/..%2foutside.txt",
    "/files/ask1/%2Fplan.txt",
    "/files/ask1/link.txt",
    "/files/ask1/bad.exe",
    "/files/ask1/pic.jpg",
    "/files/ask1/outside.txt",
    "/files/nope/plan.txt",
    "/files/ask1/",
])
def test_path_escapes_get_404(running, path):
    assert send(running.server_port, "GET", path)[0] == 404


def test_conveyor_alive_when_pid_and_ts_are_fresh(running, root):
    run = root / "run"
    run.mkdir()
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (run / "conveyor.json").write_text(json.dumps({"pid": os.getpid(), "ts": stamp}))
    data = json.loads(send(running.server_port, "GET", "/api/state")[2])
    assert data["conveyor_alive"] is True


def test_unchanged_ledger_is_not_replayed_twice(running, root, monkeypatch):
    calls = []
    real_load = ledger.load

    def counting(path):
        calls.append(path)
        return real_load(path)

    monkeypatch.setattr(ledger, "load", counting)
    port = running.server_port
    send(port, "GET", "/api/state")
    send(port, "GET", "/api/state")
    assert len(calls) == 1
    ledger.append(root, [{"type": "goal", "id": "g2", "title": "Two", "priority": 2}], by="cli")
    send(port, "GET", "/api/state")
    assert len(calls) == 2


def test_two_answers_at_once_both_land_whole(running, root):
    port = running.server_port
    barrier = threading.Barrier(2)
    statuses = []

    def post(text):
        barrier.wait()
        statuses.append(answer(port, {"ask": "ask1", "rev": 1, "answer": "change", "note": text}))

    threads = [threading.Thread(target=post, args=(f"note {i}",)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert statuses == [200, 200]
    loaded = ledger.load(root)
    assert loaded["error"] is None
    assert len(loaded["decisions"]) == 2


def test_busy_port_gives_one_line_naming_the_port(root, capsys):
    held = make_server(root, 0)
    port = held.server_port
    try:
        with pytest.raises(SystemExit) as exit_info:
            serve(root, port)
    finally:
        held.server_close()
    assert exit_info.value.code == 1
    err = capsys.readouterr().err
    assert str(port) in err
    assert err.count("\n") == 1
    assert "Traceback" not in err


def test_broken_request_does_not_kill_server(running):
    port = running.server_port
    answer(port, "not json at all")
    assert send(port, "GET", "/api/state")[0] == 200


def test_attention_gives_loops_and_the_poll_wait(running):
    _, _, body = send(running.server_port, "GET", "/api/state")
    attention = json.loads(body)["attention"]
    assert set(attention) == {"loops", "next_poll_s"}
    assert attention["loops"] == []
    assert attention["next_poll_s"] == 1200


def test_attention_poll_wait_is_null_without_review_command(running, root):
    config = dict(CONFIG, review={"every_s": 1200, "command": [], "max_rescues": 2})
    (root / "factory.json").write_text(json.dumps(config), encoding="utf-8")
    _, _, body = send(running.server_port, "GET", "/api/state")
    data = json.loads(body)
    assert data["attention"]["next_poll_s"] is None
    assert data["attention"]["loops"] == []


def test_attention_reads_max_every_s_and_hides_command(running, root):
    config = dict(CONFIG, review={"every_s": 60, "max_every_s": 300, "command": ["claude", "secret-token"]})
    (root / "factory.json").write_text(json.dumps(config), encoding="utf-8")
    _, _, body = send(running.server_port, "GET", "/api/state")
    assert json.loads(body)["attention"]["next_poll_s"] == 60
    assert b"secret-token" not in body


def test_failed_review_with_broken_ledger_still_answers(running, root):
    ledger.append(root, [{"type": "review", "seq_seen": 0, "summary": "review failed: exit 1",
                          "cost_usd": 0.0, "ok": False}], by="conveyor")
    with open(ledger.ledger_file(root), "a", encoding="utf-8") as handle:
        handle.write("this is not json\n")
    status, _, body = send(running.server_port, "GET", "/api/state")
    data = json.loads(body)
    assert status == 200
    assert data["state"]["error"] is not None
    assert [loop["kind"] for loop in data["attention"]["loops"]] == ["review-failed"]
    assert data["attention"]["next_poll_s"] is not None
