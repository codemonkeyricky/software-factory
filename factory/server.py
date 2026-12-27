"""Local dashboard server: one page, a state feed, ask previews and answers.

Standard library only. The ledger is the only source of truth; this module
reads it, never writes it, except for answers which go through ledger.append.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

from factory import attention, ledger, metrics

DEFAULT_PORT = 8990
MAX_BODY = 16 * 1024
METRICS_EVERY_S = 1.0
CONVEYOR_FRESH_S = 15.0
LOCAL_NAMES = ("127.0.0.1", "localhost")
WEB_PAGE = Path(__file__).resolve().parent.parent / "web" / "index.html"
PAGE_CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'unsafe-inline'")
CONTENT_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".glb": "model/gltf-binary",
    ".txt": "text/plain; charset=utf-8",
    ".json": "application/json",
    ".pdf": "application/pdf",
}


def read_config(root):
    """Return factory.json as a dict, or {} when it is missing or broken."""
    try:
        data = json.loads((Path(root) / "factory.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def station_view(spec):
    """Return the public fields of one station: kind, wip and retries only."""
    spec = spec if isinstance(spec, dict) else {}
    return {
        "kind": spec.get("kind", "script"),
        "wip": spec.get("wip", 1),
        "retries": spec.get("retries", 1),
    }


def config_view(config):
    """Return the part of the config the page may see; no commands or paths."""
    stations = config.get("stations")
    budget = config.get("budget")
    review = config.get("review")
    budget = budget if isinstance(budget, dict) else {}
    review = review if isinstance(review, dict) else {}
    if not isinstance(stations, dict):
        stations = {}
    return {
        "name": config.get("name"),
        "stations": {sid: station_view(spec) for sid, spec in stations.items()},
        "default_route": config.get("default_route", []),
        "budget": {"run_usd": budget.get("run_usd"), "day_usd": budget.get("day_usd")},
        "review": {"max_rescues": review.get("max_rescues")},
    }


def _seconds(value, default):
    """Return value as a number of seconds, or default when it is not one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return default
    return value


def attention_view(state, config):
    """Return the open loops and, when a review command is set, the wait before the next poll.

    The command itself is never returned; only the number of seconds.
    """
    review = config.get("review")
    review = review if isinstance(review, dict) else {}
    every_s = _seconds(review.get("every_s"), 1200)
    max_every_s = _seconds(review.get("max_every_s"), 14400)
    command = review.get("command")
    next_poll = None
    if isinstance(command, list) and command:
        next_poll = attention.next_poll_s(state, every_s, max_every_s)
    return {"loops": attention.open_loops(state), "next_poll_s": next_poll}


def pid_exists(pid):
    """Return True when a process with this pid exists."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def conveyor_alive(root):
    """Return True when run/conveyor.json is fresh and its pid exists."""
    try:
        info = json.loads((Path(root) / "run" / "conveyor.json").read_text(encoding="utf-8"))
        pid = info["pid"]
        stamp = datetime.fromisoformat(str(info["ts"]).replace("Z", "+00:00"))
    except (OSError, ValueError, KeyError, TypeError):
        return False
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - stamp).total_seconds()
    return age < CONVEYOR_FRESH_S and pid_exists(pid)


def ledger_key(root):
    """Return the ledger file's size and mtime, or None when it is missing."""
    try:
        info = ledger.ledger_file(root).stat()
    except FileNotFoundError:
        return None
    return (info.st_size, info.st_mtime_ns)


class StateCache:
    """Keeps the replayed state keyed by ledger size and mtime, and metrics at most once a second."""

    def __init__(self, root):
        self.root = Path(root)
        self.lock = threading.Lock()
        self.key = None
        self.loaded = None
        self.metrics_lock = threading.Lock()
        self.metrics_at = 0.0
        self.metric_view = None

    def state(self):
        """Return the replayed ledger state, replaying only when the ledger changed."""
        with self.lock:
            key = ledger_key(self.root)
            if self.loaded is None or key != self.key:
                self.loaded = ledger.load(self.root)
                self.key = key
            return self.loaded

    def snapshot(self):
        """Return (state, metrics, config) for the page."""
        state = self.state()
        config = read_config(self.root)
        with self.metrics_lock:
            now_mono = time.monotonic()
            if self.metric_view is None or now_mono - self.metrics_at >= METRICS_EVERY_S:
                self.metric_view = metrics.compute(state, config, datetime.now(timezone.utc))
                self.metrics_at = now_mono
            return state, self.metric_view, config


def clean_segment(raw):
    """Return one decoded URL segment, or None when it could escape its folder."""
    text = unquote(raw)
    if text in ("", ".", "..") or "/" in text or "\\" in text or "\x00" in text:
        return None
    return text


def preview_file(root, state, raw_ask, raw_name):
    """Return (path, content type) of an allowed preview file, or None."""
    ask_id, name = clean_segment(raw_ask), clean_segment(raw_name)
    if ask_id is None or name is None:
        return None
    ask = next((a for a in state["asks"] if a["id"] == ask_id), None)
    if ask is None or name not in ask["files"]:
        return None
    content_type = CONTENT_TYPES.get(Path(name).suffix.lower())
    folder = (Path(root) / "ledger" / "files" / ask_id).resolve()
    path = folder / name
    if content_type is None or not path.is_file():
        return None
    real = path.resolve()
    if not real.is_relative_to(folder):
        return None
    return real, content_type


class DashboardHandler(BaseHTTPRequestHandler):
    """Routes the dashboard's GET and POST requests."""

    server_version = "factory"

    def log_message(self, format, *args):
        """Drop request logs so nothing is printed per request."""

    def do_GET(self):
        """Serve the page, the state feed or a preview file."""
        self._guard(self._get)

    def do_POST(self):
        """Accept an answer to an ask."""
        self._guard(self._post)

    def _guard(self, action):
        """Run a request action; a broken request gets a 500 and the server goes on."""
        try:
            action()
        except OSError:
            return
        except Exception:
            with contextlib.suppress(OSError):
                self._text(500, "internal error")

    def _local_hosts(self):
        """Return the Host values this server answers to."""
        return {f"{name}:{self.server.server_port}" for name in LOCAL_NAMES}

    def _host_ok(self):
        """Return True when the Host header names this server."""
        return self.headers.get("Host") in self._local_hosts()

    def _origin_ok(self):
        """Return True when an Origin header, if sent, names this server."""
        origin = self.headers.get("Origin")
        return origin is None or origin in {f"http://{host}" for host in self._local_hosts()}

    def _get(self):
        """Route a GET request."""
        if not self._host_ok():
            return self._text(403, "forbidden host")
        path = self.path.split("?", 1)[0]
        if path == "/":
            return self._page()
        if path == "/api/state":
            return self._state()
        parts = path.split("/")
        if len(parts) == 4 and parts[1] == "files":
            return self._preview(parts[2], parts[3])
        return self._text(404, "not found")

    def _page(self):
        """Send the dashboard page with its Content-Security-Policy."""
        try:
            body = WEB_PAGE.read_bytes()
        except OSError:
            return self._text(500, "dashboard page is missing")
        self._send(200, body, "text/html; charset=utf-8", [("Content-Security-Policy", PAGE_CSP)])

    def _state(self):
        """Send the state feed as JSON."""
        state, metric_view, config = self.server.cache.snapshot()
        payload = {
            "state": state,
            "metrics": metric_view,
            "config": config_view(config),
            "can_answer": self.server.can_answer,
            "conveyor_alive": conveyor_alive(self.server.root),
            "attention": attention_view(state, config),
        }
        self._json(200, payload)

    def _preview(self, raw_ask, raw_name):
        """Send one file that an ask names, or 404."""
        found = preview_file(self.server.root, self.server.cache.state(), raw_ask, raw_name)
        if found is None:
            return self._text(404, "not found")
        path, content_type = found
        self._send(200, path.read_bytes(), content_type)

    def _post(self):
        """Append a user answer to the ledger."""
        if self.path.split("?", 1)[0] != "/api/answer":
            return self._text(404, "not found")
        if not self._host_ok() or not self._origin_ok():
            return self._json(403, {"error": "forbidden host or origin"})
        if not self.server.can_answer:
            return self._json(403, {"error": "answers are off"})
        kind = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if kind != "application/json":
            return self._json(400, {"error": "content type must be application/json"})
        length = self._length()
        if length < 0:
            return self._json(400, {"error": "bad Content-Length"})
        if length > MAX_BODY:
            self.close_connection = True
            return self._json(413, {"error": "body is larger than 16 kB"})
        event = self._answer_event(self.rfile.read(length))
        if event is None:
            return self._json(400, {"error": "body must be a JSON object"})
        try:
            ledger.append(self.server.root, [event], by="user")
        except ledger.LedgerError as exc:
            return self._json(400, {"error": str(exc)})
        self._json(200, {"ok": True})

    def _length(self):
        """Return the Content-Length header as an int, or -1 when it is bad."""
        try:
            return int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return -1

    @staticmethod
    def _answer_event(body):
        """Return the answer event for a JSON body, or None when it is not an object."""
        try:
            fields = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        if not isinstance(fields, dict):
            return None
        return {
            "type": "answer",
            "ask": fields.get("ask"),
            "rev": fields.get("rev"),
            "answer": fields.get("answer"),
            "note": fields.get("note", ""),
        }

    def _json(self, status, payload):
        """Send a JSON response."""
        body = json.dumps(payload, default=str).encode("utf-8")
        self._send(status, body, "application/json")

    def _text(self, status, text):
        """Send a plain text response."""
        self._send(status, (text + "\n").encode("utf-8"), "text/plain; charset=utf-8")

    def _send(self, status, body, content_type, extra=()):
        """Send a full response with the shared headers."""
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in extra:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)


def make_server(root, port, host="127.0.0.1", can_answer=True):
    """Return a bound dashboard server for root; call serve_forever to run it."""
    server = ThreadingHTTPServer((host, port), DashboardHandler)
    server.root = Path(root)
    server.cache = StateCache(server.root)
    server.can_answer = can_answer
    return server


def serve(root, port=None):
    """Serve the dashboard for root until interrupted.

    port defaults to factory.json's port, else 8990. A port that cannot be
    bound gives one line on stderr and exit status 1.
    """
    if port is None:
        configured = read_config(root).get("port", DEFAULT_PORT)
        port = configured if isinstance(configured, int) and not isinstance(configured, bool) else DEFAULT_PORT
    try:
        server = make_server(root, port)
    except OSError as exc:
        print(f"cannot serve on port {port}: {exc.strerror or exc}", file=sys.stderr)
        raise SystemExit(1) from None
    print(f"dashboard on http://127.0.0.1:{server.server_port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
