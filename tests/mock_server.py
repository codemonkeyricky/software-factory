"""Mock factory server for web/index.html: a made-up state, no ledger, stdlib only.

Run: python3 tests/mock_server.py [PORT] [--fixture PATH]   (default 9131, bound to 127.0.0.1)

Every field has the shape ledger.load and metrics.compute return. With --fixture,
GET /api/state returns the JSON file at PATH instead of the made-up state.

Routes: GET / (the page), GET /api/state[?case=normal|empty|error|noanswer|done],
POST /api/answer (checked like the contract), GET /files/<ask>/<name>,
and GET /mock/answers (mock only: every answer body received so far).
"""

import json
import sys
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "web" / "index.html"
DEFAULT_PORT = 9131
BODY_LIMIT = 16 * 1024
ROUTE = ["plan", "build", "check", "signoff"]
CASES = ("normal", "empty", "error", "noanswer", "done")
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")
DONE_BY_HOUR = [0, 0, 1, 0, 2, 3, 0, 1, 0, 0, 0, 0, 2, 1, 0, 4, 0, 0, 0, 0, 1, 0, 0, 2]
RUN_MINUTES_AGO = {"u3": 40, "u4": 9, "u5": 5}
FIXTURE = None

CONFIG = {
    "name": "Mock factory",
    "port": 8990,
    "stations": {
        "plan": {"kind": "agent", "wip": 1, "command": ["claude"], "prompt": "agents/plan.md", "checks": []},
        "build": {"kind": "agent", "wip": 2, "command": ["claude"], "prompt": "agents/build.md", "checks": []},
        "check": {
            "kind": "script",
            "wip": 2,
            "command": ["python3", "check.py"],
            "checks": [{"name": "fit-test", "command": ["python3", "fit.py"]}],
        },
        "signoff": {"kind": "human", "wip": 1, "command": [], "checks": []},
    },
    "default_route": ROUTE,
    "budget": {"run_usd": 1, "day_usd": 10},
    "review": {"every_s": 1200, "command": ["claude"], "max_rescues": 2},
    "station_stop_after": 3,
    "git": None,
}

ASKS = [
    {
        "id": "u7-signoff",
        "title": "Sign off the sensor wiring",
        "question": "Does the wiring pass the bench test?",
        "kind": "approve",
        "options": [],
        "recommend": "Approve, the bench test passed twice",
        "files": ["wiring.png", "bench.jpg", "model.glb", "notes.txt"],
        "unit": "u7",
    },
    {
        "id": "choose-finish",
        "title": "Choose the finish",
        "question": "Which finish goes on the lid?",
        "kind": "choice",
        "options": [
            {"id": "matte", "label": "Matte"},
            {"id": "gloss", "label": "Gloss"},
            {"id": "raw", "label": "Leave raw"},
        ],
        "recommend": "Matte, it hides layer lines",
        "files": [],
        "unit": "u8",
    },
    {
        "id": "paint-note",
        "title": "Colour for the dial",
        "question": "What colour should the dial be?",
        "kind": "text",
        "options": [],
        "recommend": None,
        "files": ["dial.png"],
        "unit": "u9",
    },
]

ANSWERS = {}
RECEIVED = []
TICK = [0]
LOCK = threading.Lock()


def utc_now():
    """Current time in UTC, whole seconds."""
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(moment):
    """Format a UTC moment the way the ledger stamps events (ends in Z)."""
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_offset(moment):
    """Format a UTC moment the way metrics.compute does (datetime isoformat)."""
    return moment.isoformat()


def unit(uid, title, goal, state, step, **fields):
    """One unit as ledger.load returns it, with defaults for every field."""
    base = {
        "id": uid,
        "goal": goal,
        "title": title,
        "brief": f"Brief for {title}.",
        "route": ROUTE,
        "needs": [],
        "priority": 5,
        "params": {},
        "created_seq": 1,
        "started_at": None,
        "finished_at": None,
        "stopped_reason": None,
        "goto_note": None,
        "last_fail": None,
        "state": state,
        "step": step,
        "steps": len(ROUTE),
        "attempt": 1,
        "rescues": 0,
        "progress": 0.0,
        "run": None,
        "waiting_on": [],
    }
    base.update(fields)
    return base


def normal_units(tick, now):
    """Twelve units that cover every state; progress moves with each call."""

    def ago(minutes):
        return iso(now - timedelta(minutes=minutes))

    hinge = min(0.95, 0.35 + 0.01 * tick)
    gears = min(0.9, 0.10 + 0.005 * tick)
    return [
        unit("u1", "Mill the bracket", "g1", "done", 4, progress=1.0,
             started_at=ago(180), finished_at=ago(50)),
        unit("u2", "Print the lid", "g1", "done", 4, progress=1.0,
             started_at=ago(150), finished_at=ago(20)),
        unit("u3", "Draft the hinge", "g1", "working", 1, attempt=2, progress=hinge,
             run="r3", started_at=ago(180)),
        unit("u4", "Cut the gears", "g2", "working", 1, progress=gears, run="r4",
             started_at=ago(9)),
        unit("u5", "Sand the arm", "g2", "working", 0, progress=0.5, run="r5",
             started_at=ago(5)),
        unit("u6", "Glue the frame", "g2", "stopped", 2, attempt=3, progress=0.6,
             started_at=ago(70), stopped_reason="Attempts used up",
             last_fail={
                 "station": "check",
                 "note": "fit-test failed",
                 "checks": [{"name": "fit-test", "ok": False, "exit": 1, "seconds": 4.2,
                             "tail": "gap 0.6 mm at the left rail\nexpected 0.2 mm"}],
             }),
        unit("u7", "Wire the sensor", "g3", "needs_human", 3, progress=1.0,
             waiting_on=["ask:u7-signoff"], started_at=ago(200)),
        unit("u8", "Choose the finish", "g3", "needs_human", 2, progress=0.5,
             waiting_on=["ask:choose-finish"], started_at=ago(95)),
        unit("u9", "Paint the dial", "g3", "needs_human", 0, progress=0.0,
             waiting_on=["ask:paint-note"], started_at=ago(12)),
        unit("u10", "Old spacer", "g3", "dropped", 0),
        unit("u11", "Assemble the case", "g1", "blocked", 0, waiting_on=["unit:u3"]),
        unit("u12", "Pack the box", "g2", "ready", 0),
    ]


def done_units(now):
    """Every unit finished or dropped, for the done case."""
    return [
        unit("d1", "Mill the bracket", "g1", "done", 4, progress=1.0,
             started_at=iso(now - timedelta(hours=3)), finished_at=iso(now - timedelta(minutes=30))),
        unit("d2", "Print the lid", "g1", "done", 4, progress=1.0,
             started_at=iso(now - timedelta(hours=2)), finished_at=iso(now - timedelta(minutes=5))),
        unit("d3", "Old spacer", "g1", "dropped", 0),
    ]


def run_fields(item):
    """Progress reported by an open run. Runs with no progress report 0, 0 and no note."""
    if item["id"] == "u3":
        total = 20
        return {"done": round(item["progress"] * total), "total": total, "note": "fitting pins"}
    if item["id"] == "u4":
        return {"done": 0, "total": 0, "note": None}
    return {"done": 0, "total": 0, "note": "waiting for the tool"}


def run_rows(units, now):
    """Open runs for the working units, in the shape of state.runs."""
    rows = []
    for item in units:
        if item["run"] is None:
            continue
        started = now - timedelta(minutes=RUN_MINUTES_AGO.get(item["id"], 5))
        rows.append(dict({
            "run": item["run"],
            "unit": item["id"],
            "step": item["step"],
            "station": ROUTE[item["step"]],
            "attempt": item["attempt"],
            "started": iso(started),
            "ended": None,
            "result": None,
            "cost_usd": 0.0,
            "pid": 1000,
            "pid_start": 1,
            "checks": [],
        }, **run_fields(item)))
    return rows


def asks_with_state(asks):
    """Add rev, state and answer to each ask from the answers given so far."""
    out = []
    for ask in asks:
        entry = dict(ask, rev=1, state="open", answer=None)
        given = ANSWERS.get(ask["id"])
        if given is not None:
            entry["state"] = "answered"
            entry["answer"] = given["answer"]
        out.append(entry)
    return out


def decisions():
    """Answers given, newest first, in the shape of state.decisions."""
    return [
        {"seq": 44, "ts": "2026-12-26T13:10:00Z", "ask": "choose-finish", "rev": 1,
         "answer": "matte", "note": ""},
        {"seq": 43, "ts": "2026-12-26T12:05:00Z", "ask": "paint-note", "rev": 1,
         "answer": "text", "note": "Dark green"},
        {"seq": 40, "ts": "2026-12-26T11:50:00Z", "ask": "u7-signoff", "rev": 1,
         "answer": "change", "note": "Recheck the left pin"},
        {"seq": 35, "ts": "2026-12-26T09:40:00Z", "ask": "paint-note", "rev": 1,
         "answer": "text", "note": "Blue"},
    ]


def goals_for(case):
    """Goals with counts that match the normal units."""
    if case == "done":
        return [{"id": "g1", "title": "Desk orrery parts", "priority": 1, "units": 2, "units_done": 2}]
    return [
        {"id": "g1", "title": "Desk orrery parts", "priority": 1, "units": 4, "units_done": 2},
        {"id": "g2", "title": "Hand-cranked gear", "priority": 2, "units": 4, "units_done": 0},
        {"id": "g3", "title": "Sensor and finish", "priority": 3, "units": 3, "units_done": 0},
    ]


def done_by_hour(now, case):
    """Done units for each of the last 24 hours, oldest first, as metrics.compute gives them."""
    current = now.replace(minute=0, second=0, microsecond=0)
    counts = [0] * 24 if case == "empty" else DONE_BY_HOUR
    return [{"hour": iso_offset(current - timedelta(hours=23 - i)), "done": n}
            for i, n in enumerate(counts)]


def metrics(units, now, case):
    """The metrics block: counts, a finish estimate and per-station numbers."""
    done = sum(1 for item in units if item["state"] == "done")
    dropped = sum(1 for item in units if item["state"] == "dropped")
    total = len(units) - dropped
    left = total - done
    stations = {}
    for station, config in CONFIG["stations"].items():
        busy = sum(1 for item in units if item["state"] in ("working", "needs_human")
                   and ROUTE[item["step"]] == station)
        queue = sum(1 for item in units if item["state"] == "ready" and ROUTE[item["step"]] == station)
        stations[station] = {
            "wip": config["wip"],
            "busy": busy,
            "queue": queue,
            "cycle_s": None if case == "empty" else 600,
            "first_pass": None if case == "empty" else 0.8,
        }
    finished = left == 0
    if case == "empty":
        eta_reason = "not enough data yet"
    elif finished:
        eta_reason = "all done"
    else:
        eta_reason = ""
    return {
        "left": left,
        "done": done,
        "total": total,
        "eta": None if finished or case == "empty" else iso_offset(now + timedelta(hours=2, minutes=10)),
        "eta_reason": eta_reason,
        "stations": stations,
        "bottleneck": None if case == "empty" else "build",
        "top_failures": [] if case == "empty" else [
            {"station": "check", "check": "fit-test", "count": 3},
            {"station": "build", "check": "lint", "count": 1},
        ],
        "done_by_hour": done_by_hour(now, case),
    }


def reviews_for(case, now):
    """One orchestrator review twelve minutes ago for the rich cases, none otherwise."""
    if case not in ("normal", "error", "noanswer"):
        return []
    return [{"seq": 40, "ts": iso(now - timedelta(minutes=12)), "seq_seen": 39,
             "summary": "Checked the line; nothing to change.", "cost_usd": 0.12, "ok": True}]


def attention_for(case, now):
    """Open loops and the wait before the next poll; the next poll is 1200 s after the review above."""
    if case not in ("normal", "error", "noanswer"):
        return {"loops": [], "next_poll_s": None}
    loops = [
        {"kind": "stopped", "id": "u6", "text": "\"Glue the frame\" is stopped: attempts used up"},
        {"kind": "paused", "id": "check",
         "text": "Station check is paused by the conveyor: 3 units failed in a row"},
    ]
    return {"loops": loops, "next_poll_s": 1200}


def build_state(case, tick):
    """Return the /api/state body for one case."""
    now = utc_now()
    rich = case in ("normal", "error", "noanswer")
    if rich:
        units = normal_units(tick, now)
    elif case == "done":
        units = done_units(now)
    else:
        units = []
    asks = asks_with_state(ASKS) if rich else []
    return {
        "state": {
            "seq": 0 if case == "empty" else 42,
            "error": "Line file has a bad line at 17" if case == "error" else None,
            "goals": goals_for(case) if units else [],
            "units": units,
            "stations": {"check": {"paused": True, "reason": "3 units failed in a row"}} if rich else {},
            "asks": asks,
            "decisions": decisions() if rich else [],
            "runs": run_rows(units, now),
            "reviews": reviews_for(case, now),
            "cost_today": 0.0 if case == "empty" else 3.42,
        },
        "metrics": metrics(units, now, case),
        "config": CONFIG,
        "can_answer": case != "noanswer",
        "conveyor_alive": case != "error",
        "attention": attention_for(case, now),
    }


def answer_problem(body):
    """Return the error text for a bad answer body, or None if it is good."""
    if not isinstance(body, dict):
        return "The answer must be a JSON object."
    ask = next((item for item in ASKS if item["id"] == body.get("ask")), None)
    if ask is None:
        return "No open question has that id."
    if body.get("rev") != 1:
        return "This question changed. Look at it again."
    note = body.get("note")
    if note is not None and not isinstance(note, str):
        return "The note must be text."
    answer = body.get("answer")
    if ask["kind"] == "approve":
        valid = answer in ("yes", "change")
    elif ask["kind"] == "choice":
        valid = answer in [option["id"] for option in ask["options"]]
    else:
        valid = answer == "text"
    if not valid:
        return "That is not a valid answer to this question."
    if answer in ("change", "text") and not (note or "").strip():
        return "A note is needed for this answer."
    return None


class Handler(BaseHTTPRequestHandler):
    """Serves the page, the made-up state and the answer endpoint."""

    server_version = "MockFactory"

    def log_message(self, fmt, *args):
        """Keep the console quiet."""

    def send_bytes(self, status, content_type, payload):
        """Write one complete response."""
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def send_json(self, status, obj):
        """Write a JSON response."""
        self.send_bytes(status, "application/json", json.dumps(obj).encode("utf-8"))

    def host_ok(self):
        """Host and Origin must name this server on 127.0.0.1 or localhost."""
        port = self.server.server_address[1]
        host = self.headers.get("Host", "")
        if host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return False
        origin = self.headers.get("Origin")
        return origin is None or origin == f"http://{host}"

    def do_GET(self):
        """Serve the page, the state, a ledger file or the mock answer log."""
        if not self.host_ok():
            self.send_json(403, {"error": "Host or Origin not allowed."})
            return
        parts = urlsplit(self.path)
        query = parse_qs(parts.query)
        if parts.path == "/":
            self.send_bytes(200, "text/html; charset=utf-8", PAGE.read_bytes())
        elif parts.path == "/api/state":
            if FIXTURE is not None:
                self.send_json(200, json.loads(Path(FIXTURE).read_text(encoding="utf-8")))
                return
            with LOCK:
                TICK[0] += 1
                tick = TICK[0]
            case = query.get("case", ["normal"])[0]
            case = case if case in CASES else "normal"
            self.send_json(200, build_state(case, tick))
        elif parts.path == "/mock/answers":
            with LOCK:
                self.send_json(200, {"received": list(RECEIVED)})
        elif parts.path.startswith("/files/"):
            self.serve_file(parts.path)
        else:
            self.send_json(404, {"error": "Not found."})

    def serve_file(self, path):
        """Serve a file only when an ask names it."""
        pieces = [unquote(piece) for piece in path.split("/")[2:]]
        if len(pieces) != 2:
            self.send_json(404, {"error": "Not found."})
            return
        ask_id, name = pieces
        ask = next((item for item in ASKS if item["id"] == ask_id), None)
        if ask is None or name not in ask["files"]:
            self.send_json(404, {"error": "Not found."})
            return
        if name.lower().endswith(IMAGE_EXTENSIONS):
            svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="320" height="200">'
                   f'<rect width="320" height="200" fill="#c9d3d9"/>'
                   f'<text x="16" y="110" font-size="18" font-family="sans-serif">{name}</text></svg>')
            self.send_bytes(200, "image/svg+xml", svg.encode("utf-8"))
        else:
            self.send_bytes(200, "text/plain; charset=utf-8", f"Mock file {name}\n".encode("utf-8"))

    def do_POST(self):
        """Check an answer like the contract and record it."""
        if not self.host_ok():
            self.send_json(403, {"error": "Host or Origin not allowed."})
            return
        if urlsplit(self.path).path != "/api/answer":
            self.send_json(404, {"error": "Not found."})
            return
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length > BODY_LIMIT:
            self.send_json(400, {"error": "The answer is too long."})
            return
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.send_json(400, {"error": "The answer is not valid JSON."})
            return
        with LOCK:
            RECEIVED.append(body)
            problem = answer_problem(body)
            if problem is None:
                ANSWERS[body["ask"]] = {"rev": body["rev"], "answer": body["answer"], "note": body.get("note")}
        if problem is not None:
            self.send_json(400, {"error": problem})
        else:
            self.send_json(200, {"ok": True})


def main():
    """Start the mock on 127.0.0.1 at the port from argv, optionally serving a fixture file."""
    global FIXTURE
    args = sys.argv[1:]
    if "--fixture" in args:
        at = args.index("--fixture")
        FIXTURE = args[at + 1]
        del args[at:at + 2]
    port = int(args[0]) if args else DEFAULT_PORT
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"mock factory on http://127.0.0.1:{port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
