"""Event ledger: checked appends, replayed state and waiting.

ledger/ledger.jsonl holds one JSON event per line. _Replay holds every rule:
load and append both replay through it, so each rule exists once. Field rules
live in event.schema.json and are checked by _problem below.
"""

from __future__ import annotations

import contextlib
import fcntl
import functools
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

EVENT_TYPES = (
    "goal", "unit", "unit_drop", "unit_retry", "step_start", "progress",
    "step_end", "station", "ask", "answer", "ask_close", "review",
)
BY_VALUES = ("user", "conveyor", "orchestrator", "cli")
CONVEYOR_ONLY = ("step_start", "progress", "step_end", "review")
ENVELOPE = ("v", "seq", "ts", "by")
UNIT_FIELDS = ("goal", "title", "brief", "needs", "priority", "params")
UNIT_VIEW_KEYS = (
    "id", "goal", "title", "brief", "route", "needs", "priority", "params",
    "created_seq", "started_at", "finished_at", "stopped_reason", "stopped_seq",
    "goto_note", "last_fail", "arrived_seq",
)
SCHEMA_PATH = Path(__file__).with_name("event.schema.json")


class LedgerError(ValueError):
    """A refused append, or a rule that a ledger line broke."""


class BrokenLedger(LedgerError):
    """The ledger file holds a bad line, so nothing can be appended until it is fixed."""


def ledger_file(root):
    """Return the path of the ledger file under root."""
    return Path(root) / "ledger" / "ledger.jsonl"


def _read_bytes(root):
    """Return the ledger bytes, or b"" when there is no file yet."""
    try:
        return ledger_file(root).read_bytes()
    except FileNotFoundError:
        return b""


def _locked_read(root, mode):
    """Return the ledger bytes read while holding an flock of mode."""
    ledger_dir = Path(root) / "ledger"
    if not ledger_dir.is_dir():
        return b""
    with open(ledger_dir / ".lock", "a") as lock:
        fcntl.flock(lock, mode)
        return _read_bytes(root)


def _config(root):
    """Return factory.json as a dict, or {} when it is missing or broken."""
    try:
        data = json.loads((Path(root) / "factory.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _now():
    """Return the current UTC time as an ISO string ending in Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@functools.cache
def _schema():
    """Return the parsed event schema, read once."""
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


_TYPE_CLASSES = {"string": str, "array": list, "object": dict}


def _is_type(value, name):
    """Return True when value has the JSON Schema type name."""
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if name == "boolean":
        return isinstance(value, bool)
    if name == "null":
        return value is None
    return isinstance(value, _TYPE_CLASSES[name])


def _same(value, option):
    """Return True when value equals an enum option of the same JSON type."""
    return type(value) is type(option) and value == option


def _problem(value, schema, root, where):
    """Return the first way value breaks schema, or None when it fits."""
    if "$ref" in schema:
        target = root
        for part in schema["$ref"][2:].split("/"):
            target = target[part]
        return _problem(value, target, root, where)
    names = schema.get("type")
    if names is not None:
        names = names if isinstance(names, list) else [names]
        if not any(_is_type(value, name) for name in names):
            return f"{where} should be {' or '.join(names)}"
    if "enum" in schema and not any(_same(value, o) for o in schema["enum"]):
        return f"{where} is not an allowed value"
    if isinstance(value, str):
        # fullmatch, so that a trailing newline cannot slip past the $ anchor
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
            return f"{where} has a bad format"
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            return f"{where} is too long"
    if _is_type(value, "number") and "minimum" in schema and value < schema["minimum"]:
        return f"{where} is below the minimum"
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            return f"{where} has too few items"
        for index, item in enumerate(value):
            if "items" in schema:
                problem = _problem(item, schema["items"], root, f"{where}[{index}]")
                if problem:
                    return problem
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                return f"{where} misses {key}"
        properties = schema.get("properties", {})
        for key, item in value.items():
            if key in properties:
                problem = _problem(item, properties[key], root, f"{where}.{key}")
                if problem:
                    return problem
            elif schema.get("additionalProperties") is False:
                return f"{where} has unknown field {key}"
    return None


def _schema_problem(event):
    """Return why an event breaks the schema, or None when it fits."""
    kind = event.get("type")
    if kind not in EVENT_TYPES:
        return f"unknown event type {kind!r}"
    return _problem(event, {"$ref": f"#/$defs/{kind}"}, _schema(), "event")


def _parse_line(raw, number):
    """Return (event, None) for a valid line, or (None, why) for a bad one."""
    try:
        event = json.loads(raw)
    except ValueError:
        return None, f"line {number}: not valid JSON"
    if not isinstance(event, dict):
        return None, f"line {number}: not a JSON object"
    problem = _schema_problem(event)
    if problem is None and event["seq"] != number:
        problem = f"seq {event['seq']} is not {number}"
    if problem is not None:
        return None, f"line {number}: {problem}"
    return event, None


def _is_done(unit):
    """Return True when every step of a unit has passed."""
    return unit["step"] >= len(unit["route"])


def _clamp(value):
    """Return value limited to 0..1."""
    return min(1.0, max(0.0, value))


class _Replay:
    """Replays ledger events into state. apply() enforces every rule."""

    def __init__(self, config):
        stations = config.get("stations")
        if not isinstance(stations, dict):
            stations = {}
        self.kinds = {
            sid: (spec.get("kind", "script") if isinstance(spec, dict) else "script")
            for sid, spec in stations.items()
        }
        route = config.get("default_route")
        self.default_route = list(route) if isinstance(route, list) else []
        self.seq = 0
        self.error = None
        self.goals = {}
        self.units = {}
        self.asks = {}
        self.runs = {}
        self.stations = {}
        self.reviews = []
        self.decisions = []

    def replay(self, data):
        """Apply every complete line of data; keep the first problem in error."""
        parts = data.split(b"\n")
        torn = parts.pop()
        self.seq = len(parts)
        for number, raw in enumerate(parts, start=1):
            event, problem = _parse_line(raw, number)
            if problem is None:
                try:
                    self.apply(event)
                except LedgerError as exc:
                    problem = f"line {number}: {exc}"
            if problem is not None and self.error is None:
                self.error = problem
        if torn and self.error is None:
            self.error = f"line {len(parts) + 1}: torn, no newline at end"

    def apply(self, event):
        """Check one schema-valid event against the state, then change the state."""
        getattr(self, "_on_" + event["type"])(event)

    def finish(self):
        """Check references that may point forward inside one batch."""
        for unit in self.units.values():
            for need in unit["needs"]:
                kind, _, key = need.partition(":")
                if kind == "unit" and key not in self.units:
                    raise LedgerError(f"unit {unit['id']} needs unknown unit {key}")
                if kind == "ask" and key not in self.asks:
                    raise LedgerError(f"unit {unit['id']} needs unknown ask {key}")
        if self._cyclic():
            raise LedgerError("unit needs form a cycle")

    def _cyclic(self):
        """Return True when unit needs form a cycle (Kahn's algorithm)."""
        waits = {
            uid: {key for kind, _, key in (n.partition(":") for n in u["needs"])
                  if kind == "unit" and key in self.units}
            for uid, u in self.units.items()
        }
        needed_by = {uid: [] for uid in waits}
        left = {uid: len(deps) for uid, deps in waits.items()}
        for uid, deps in waits.items():
            for dep in deps:
                needed_by[dep].append(uid)
        queue = [uid for uid, count in left.items() if count == 0]
        removed = 0
        while queue:
            dep = queue.pop()
            removed += 1
            for uid in needed_by[dep]:
                left[uid] -= 1
                if left[uid] == 0:
                    queue.append(uid)
        return removed < len(waits)

    # Lookups

    def _unit(self, uid):
        if uid not in self.units:
            raise LedgerError(f"unknown unit {uid}")
        return self.units[uid]

    def _ask(self, aid):
        if aid not in self.asks:
            raise LedgerError(f"unknown ask {aid}")
        return self.asks[aid]

    def _open_run(self, run_id):
        run = self.runs.get(run_id)
        if run is None:
            raise LedgerError(f"unknown run {run_id}")
        if run["ended"] is not None:
            raise LedgerError(f"run {run_id} is not open")
        return run

    def _known_station(self, station):
        if station not in self.kinds:
            raise LedgerError(f"unknown station {station}")

    def _check_route(self, route):
        if not route:
            raise LedgerError("empty route")
        for station in route:
            self._known_station(station)

    def _ask_for(self, uid, station):
        """Return the ask that a human step of unit uid uses, or None."""
        ask = self.asks.get((uid + "-" + station)[:64])
        return ask if ask is not None and ask["unit"] == uid else None

    def _stale(self, ask):
        """True when the unit arrived again, after the ask's revision, at a step at or before
        the last human station that asks for this ask. Moving past that station is not stale."""
        unit = self.units.get(ask["unit"]) if ask["unit"] is not None else None
        if unit is None:
            return False
        stations = [i for i, st in enumerate(unit["route"])
                    if self.kinds.get(st) == "human" and (unit["id"] + "-" + st)[:64] == ask["id"]]
        if not stations:
            return False
        last = max(stations)
        return any(step <= last and seq >= ask["rev_seq"]
                   for step, seq in unit["arrivals"].items())

    def answered_open(self, aid):
        """True when an ask has an answer that is not closed and not stale: asking it again would wipe it."""
        ask = self.asks.get(aid)
        return ask is not None and ask["answer"] is not None and not ask["closed"] and not self._stale(ask)

    def _answered_now(self, ask):
        """True when an ask is closed, or has an answer on a revision that is not stale."""
        if ask is None or self._stale(ask):
            return False
        return ask["closed"] or ask["answer"] is not None

    # Derived state

    def _waiting(self, unit):
        """Return (unit ids not done, ask ids not answered) that hold a unit back."""
        units, asks = [], []
        for need in unit["needs"]:
            kind, _, key = need.partition(":")
            if kind == "ask":
                if not self._answered_now(self.asks.get(key)):
                    asks.append(need)
            elif key not in self.units or not _is_done(self.units[key]):
                units.append(need)
        if not _is_done(unit):
            station = unit["route"][unit["step"]]
            if self.kinds.get(station) == "human" and not self._answered_now(self._ask_for(unit["id"], station)):
                asks.append("ask:" + (unit["id"] + "-" + station)[:64])
        return units, asks

    def _state(self, unit):
        """Return the derived state of a unit; the first matching rule wins."""
        if _is_done(unit):
            return "done"
        if unit["dropped"]:
            return "dropped"
        if unit["run"] is not None:
            return "working"
        if unit["stopped"]:
            return "stopped"
        units, asks = self._waiting(unit)
        if asks:
            return "needs_human"
        if units:
            return "blocked"
        return "ready"

    # Event handlers

    def _on_goal(self, event):
        self.goals[event["id"]] = {
            "id": event["id"], "title": event["title"], "priority": event["priority"],
        }

    def _on_unit(self, event):
        uid = event["id"]
        if "goal" in event and event["goal"] not in self.goals:
            raise LedgerError(f"unknown goal {event['goal']}")
        unit = self.units.get(uid)
        if unit is None:
            if "goal" not in event or "title" not in event:
                raise LedgerError(f"new unit {uid} needs goal and title")
            route = event.get("route", self.default_route)
            self._check_route(route)
            unit = self._new_unit(uid, route, event["seq"])
            self.units[uid] = unit
        elif "route" in event:
            if event["route"] != unit["route"] and self._route_fixed(unit):
                raise LedgerError(f"route of {uid} is fixed once started (or once it is retried, "
                                  "asked about, or has a human station)")
            self._check_route(event["route"])
            unit["route"] = list(event["route"])
        for key in UNIT_FIELDS:
            if key in event:
                unit[key] = event[key]

    def _route_fixed(self, unit):
        """True when an existing unit's route is fixed: it has run, been retried or asked about,
        or has a human station."""
        uid = unit["id"]
        return (unit["started_at"] is not None
                or unit["arrived_seq"] != unit["created_seq"]
                or any(self.kinds.get(st) == "human" for st in unit["route"])
                or any(ask["unit"] == uid for ask in self.asks.values()))

    @staticmethod
    def _new_unit(uid, route, seq):
        """Return the stored record of a new unit, before its goal and title are set."""
        return {
            "id": uid, "route": list(route), "goal": None, "title": None,
            "brief": "", "needs": [], "priority": 0, "params": {},
            "created_seq": seq, "step": 0, "run": None, "stopped": False,
            "stopped_reason": None, "stopped_seq": None, "dropped": False, "fails": {},
            "rescues": 0, "started_at": None, "finished_at": None, "goto_note": None,
            "last_fail": None, "arrived_seq": seq, "arrivals": {0: seq},
        }

    def _on_unit_drop(self, event):
        unit = self._unit(event["id"])
        if _is_done(unit):
            raise LedgerError(f"unit {unit['id']} is done and cannot be dropped")
        if unit["run"] is not None:
            raise LedgerError(f"unit {unit['id']} has an open run")
        unit["dropped"] = True

    def _on_unit_retry(self, event):
        unit = self._unit(event["id"])
        if unit["dropped"]:
            raise LedgerError(f"unit {unit['id']} is dropped")
        if unit["run"] is not None:
            raise LedgerError(f"unit {unit['id']} has an open run")
        step = unit["step"] if event["from_step"] is None else event["from_step"]
        if not 0 <= step < len(unit["route"]):
            raise LedgerError(f"step {step} is outside the route")
        if step > unit["step"]:
            raise LedgerError(f"retry from step {step} is past step {unit['step']} of {unit['id']}; "
                              f"a retry may name a step from 0 to {unit['step']}")
        unit.update(step=step, fails={}, stopped=False, stopped_reason=None,
                    goto_note=event["note"], finished_at=None, arrived_seq=event["seq"])
        unit["arrivals"][step] = event["seq"]
        if event["by"] == "orchestrator":
            unit["rescues"] += 1
        elif event["by"] in ("cli", "user"):
            unit["rescues"] = 0

    def _on_step_start(self, event):
        unit = self._unit(event["unit"])
        station = event["station"]
        self._known_station(station)
        if event["run"] in self.runs:
            raise LedgerError(f"run {event['run']} already exists")
        step = event["step"]
        if step != unit["step"] or step >= len(unit["route"]):
            raise LedgerError(f"wrong step {step} for unit {unit['id']}")
        if unit["route"][step] != station:
            raise LedgerError(f"wrong station {station} for unit {unit['id']}")
        if self.kinds[station] == "human":
            if event["pid"] is not None:
                raise LedgerError(f"human step {station} takes no process")
            if not self._answered_now(self._ask_for(unit["id"], station)):
                raise LedgerError(f"human step {station} of {unit['id']} has no answered ask")
        elif event["pid"] is None:
            raise LedgerError(f"step {station} needs a pid")
        state = self._state(unit)
        if state != "ready":
            raise LedgerError(f"unit {unit['id']} is {state}, not ready")
        unit["run"] = event["run"]
        if unit["started_at"] is None:
            unit["started_at"] = event["ts"]
        self.runs[event["run"]] = {
            "run": event["run"], "unit": unit["id"], "step": step, "station": station,
            "attempt": event["attempt"], "started": event["ts"], "ended": None,
            "result": None, "cost_usd": 0.0, "pid": event["pid"],
            "pid_start": event["pid_start"], "checks": [], "note": None,
            "done": 0, "total": 0,
        }

    def _on_progress(self, event):
        run = self._open_run(event["run"])
        run.update(done=event["done"], total=event["total"], note=event["note"])

    def _on_step_end(self, event):
        run = self._open_run(event["run"])
        unit = self.units[run["unit"]]
        route_len = len(unit["route"])
        result, goto, note = event["result"], event["goto"], event["note"]
        if goto is not None and not 0 <= goto <= route_len:
            raise LedgerError(f"goto {goto} is outside the route")
        if goto is None and result != "fail":
            raise LedgerError("goto may be null only on fail")
        human = self.kinds[run["station"]] == "human"
        step = run["step"]
        run.update(ended=event["ts"], result=result, checks=event["checks"],
                   cost_usd=event["cost_usd"], note=note)
        unit["run"] = None
        if goto is not None:
            unit.update(step=goto, arrived_seq=event["seq"])
            unit["arrivals"][goto] = event["seq"]
        if result == "pass":
            unit.update(last_fail=None, goto_note=None)
            if goto == route_len:
                unit["finished_at"] = event["ts"]
        elif result == "fail":
            if not human:
                unit["fails"][step] = unit["fails"].get(step, 0) + 1
            unit["last_fail"] = {
                "station": run["station"], "note": note,
                "checks": [c for c in event["checks"] if not c["ok"]],
            }
            if human:
                unit["goto_note"] = note
            if goto is None:
                unit["stopped"] = True
                unit["stopped_reason"] = note
                unit["stopped_seq"] = event["seq"]

    def _on_station(self, event):
        self._known_station(event["id"])
        self.stations[event["id"]] = {"paused": event["paused"], "reason": event["reason"],
                                      "by": event["by"]}

    def _on_ask(self, event):
        unit_id = event.get("unit")
        if unit_id is not None:
            self._unit(unit_id)
        kind, options = event["kind"], event.get("options", [])
        if kind == "choice" and not options:
            raise LedgerError(f"choice ask {event['id']} needs options")
        previous = self.asks.get(event["id"])
        self.asks[event["id"]] = {
            "id": event["id"], "title": event["title"], "question": event["question"],
            "kind": kind, "options": options, "recommend": event.get("recommend"),
            "files": event.get("files", []), "unit": unit_id,
            "rev": previous["rev"] + 1 if previous else 1, "rev_seq": event["seq"],
            "answer": None, "answer_seq": None, "closed": False,
        }

    @staticmethod
    def _answer_allowed(ask, answer):
        """Return True when answer fits the kind of ask."""
        if ask["kind"] == "approve":
            return answer in ("yes", "change")
        if ask["kind"] == "choice":
            return answer in [option["id"] for option in ask["options"]]
        return answer == "text"

    def _on_answer(self, event):
        if event["by"] != "user":
            raise LedgerError("only the user answers an ask")
        ask = self._ask(event["ask"])
        if ask["closed"]:
            raise LedgerError(f"ask {ask['id']}: this question is closed")
        if self._stale(ask):
            raise LedgerError(f"ask {ask['id']} is closed: its unit arrived again since it was asked")
        if event["rev"] != ask["rev"]:
            raise LedgerError(f"rev {event['rev']} is not current rev {ask['rev']}")
        answer = event["answer"]
        if not self._answer_allowed(ask, answer):
            raise LedgerError(f"answer {answer!r} is not allowed for kind {ask['kind']}")
        if answer in ("change", "text") and not event["note"].strip():
            raise LedgerError(f"answer {answer} needs a note")
        ask["answer"] = answer
        ask["answer_seq"] = event["seq"]
        unit = self.units.get(ask["unit"]) if ask["unit"] is not None else None
        if unit is not None and self._state(unit) == "stopped":
            unit["rescues"] = 0  # the user's decision gives a stopped unit a fresh rescue allowance
        self.decisions.append({
            "seq": event["seq"], "ts": event["ts"], "ask": ask["id"],
            "rev": event["rev"], "answer": answer, "note": event["note"],
        })

    def _on_ask_close(self, event):
        ask = self._ask(event["ask"])
        if ask["answer"] is None:
            needing = [u["id"] for u in self.units.values()
                       if not _is_done(u) and not u["dropped"]
                       and (u["id"] == ask["unit"] or ("ask:" + ask["id"]) in u["needs"])]
            if needing:
                raise LedgerError(f"ask {ask['id']} has no answer and {', '.join(needing)} still need it")
        ask["closed"] = True

    def _on_review(self, event):
        self.reviews.append({
            "seq": event["seq"], "ts": event["ts"], "seq_seen": event["seq_seen"],
            "summary": event["summary"], "cost_usd": event["cost_usd"],
            "ok": event.get("ok", True),
        })

    # Snapshot

    def view(self):
        """Return the state that load() gives."""
        return {
            "seq": self.seq,
            "error": self.error,
            "goals": self._goal_views(),
            "units": [self._unit_view(u) for u in self.units.values()],
            "stations": {sid: dict(spec) for sid, spec in self.stations.items()},
            "asks": [self._ask_view(a) for a in self.asks.values()],
            "decisions": list(reversed(self.decisions)),
            "runs": [dict(run) for run in self.runs.values()],
            "reviews": [dict(review) for review in self.reviews],
            "cost_today": self._cost_today(),
        }

    def _goal_views(self):
        views = []
        for goal in sorted(self.goals.values(), key=lambda g: (g["priority"], g["id"])):
            members = [u for u in self.units.values()
                       if u["goal"] == goal["id"] and not u["dropped"]]
            views.append(dict(goal, units=len(members),
                              units_done=sum(_is_done(u) for u in members)))
        return views

    def _unit_view(self, unit):
        state = self._state(unit)
        route, step = unit["route"], unit["step"]
        units, asks = self._waiting(unit)
        part = 0.0
        run = self.runs.get(unit["run"]) if unit["run"] is not None else None
        if run is not None and run["total"] > 0:
            part = _clamp(run["done"] / run["total"])
        progress = 1.0 if state == "done" else _clamp((step + part) / len(route))
        view = {key: unit[key] for key in UNIT_VIEW_KEYS}
        view.update(
            state=state, step=step, steps=len(route),
            attempt=1 + unit["fails"].get(step, 0), rescues=unit["rescues"],
            progress=progress, run=unit["run"], waiting_on=units + asks,
        )
        return view

    def _ask_view(self, ask):
        if ask["closed"] or self._stale(ask):
            state = "closed"
        elif ask["answer"] is not None:
            state = "answered"
        else:
            state = "open"
        return dict({k: v for k, v in ask.items() if k not in ("closed", "rev_seq")}, state=state)

    def _cost_today(self):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        costs = [run["cost_usd"] for run in self.runs.values()
                 if run["ended"] is not None and run["ended"][:10] == today]
        costs += [review["cost_usd"] for review in self.reviews
                  if review["ts"][:10] == today]
        return sum(costs)


def load(root):
    """Replay the ledger under root and return its derived state.

    Never raises for file content: a bad line is skipped and named in error.
    """
    replay = _Replay(_config(root))
    replay.replay(_locked_read(root, fcntl.LOCK_SH))
    return replay.view()


def _envelope(raw, seq, stamp, by):
    """Return a caller's event with the fields that append sets."""
    if not isinstance(raw, dict):
        raise LedgerError("an event must be an object")
    for key in ENVELOPE:
        if key in raw:
            raise LedgerError(f"{key} is set by append, not by the caller")
    return {"v": 1, "seq": seq, "ts": stamp, "by": by, **raw}


def _dump(event):
    """Return one event as a JSON line in bytes."""
    return (json.dumps(event, separators=(",", ":")) + "\n").encode("utf-8")


def append(root, events, by):
    """Check events against the ledger, then write them all or none.

    Returns the events as written, with v, seq, ts and by filled in.
    """
    if by not in BY_VALUES:
        raise LedgerError(f"unknown by {by!r}")
    if not isinstance(events, list) or not events:
        raise LedgerError("append needs a non-empty list of events")
    ledger_dir = Path(root) / "ledger"
    ledger_dir.mkdir(parents=True, exist_ok=True)
    with open(ledger_dir / ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = _read_bytes(root)
        replay = _Replay(_config(root))
        replay.replay(old)
        if replay.error is not None:
            raise BrokenLedger(f"ledger has an error, fix it before appending: {replay.error}")
        stamp = _now()
        written = []
        for index, raw in enumerate(events, start=1):
            event = _envelope(raw, replay.seq + index, stamp, by)
            problem = _schema_problem(event)
            if problem is not None:
                raise LedgerError(f"event {index}: {problem}")
            if by != "conveyor" and event["type"] in CONVEYOR_ONLY:
                raise LedgerError(f"event {index}: only the conveyor writes {event['type']}")
            if by == "orchestrator" and event["type"] == "ask" and replay.answered_open(event["id"]):
                raise LedgerError(f"event {index}: ask {event['id']} is answered: act on the answer, then close it")
            try:
                replay.apply(event)
            except LedgerError as exc:
                raise LedgerError(f"event {index}: {exc}") from None
            written.append(event)
        replay.finish()
        blob = b"".join(_dump(event) for event in written)
        _write_blob(root, blob, len(old))
    return written


def _write_blob(root, blob, old_len):
    """Append blob and fsync it; on a failed write, cut the file back to old_len and raise."""
    path = ledger_file(root)
    try:
        with open(path, "ab") as handle:
            handle.write(blob)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError:
        with contextlib.suppress(OSError):
            os.truncate(path, old_len)
        raise


def _size(root):
    """Return the ledger file size, or 0 when it does not exist."""
    try:
        return ledger_file(root).stat().st_size
    except FileNotFoundError:
        return 0


def _events_after(root, after_seq, wanted):
    """Return the schema-valid complete events after after_seq of the wanted types."""
    parts = _read_bytes(root).split(b"\n")
    parts.pop()
    found = []
    for number, raw in enumerate(parts, start=1):
        if number <= after_seq:
            continue
        event, _problem_text = _parse_line(raw, number)
        if event is not None and (wanted is None or event["type"] in wanted):
            found.append(event)
    return found


def wait(root, after_seq, types, timeout):
    """Return events after after_seq (of types, or any type when None).

    Returns as soon as there are some; returns [] when timeout seconds pass first.
    The file size is polled every 0.5 s.
    """
    wanted = None if types is None else set(types)
    deadline = time.monotonic() + timeout
    seen_size = None
    while True:
        size = _size(root)
        if size != seen_size:
            seen_size = size
            found = _events_after(root, after_seq, wanted)
            if found:
                return found
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return []
        time.sleep(min(0.5, remaining))
