"""The factory command line. Every command prints short lines; errors go to stderr with exit 1."""

import argparse
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from factory import attention, conveyor, gitwork, ledger, metrics, schedule, server

STATUS_LINES = 25
ATTENTION_LINES = 8
NEXT_LINES = 30
DEFAULT_WIP = 1
DEFAULT_WAIT_S = 60
DEFAULT_MAX_RESCUES = 2
ACTOR_ENV = "FACTORY_ACTOR"
ACTOR_ORCHESTRATOR = "orchestrator"
ADD_TYPES = ("goal", "unit")
ASK_KINDS = ("approve", "choice", "text")
DEFAULT_PRIORITY = 0
RESCUE_LIMIT = "rescue limit reached: ask the user"
CONFIG_KEYS = ("name", "port", "stations", "default_route", "budget", "review",
               "station_stop_after", "git")
STATION_KEYS = ("kind", "command", "prompt", "checks", "wip", "timeout_s", "retries",
                "on_fail", "builtin", "must_change", "commit")
STATION_KINDS = ("script", "agent", "human")
DEFAULT_PORT = 8990
DEFAULT_RETRIES = 1
DEMO_DIR = Path(__file__).resolve().parent.parent / "examples" / "demo"
STUB_CONFIG = {
    "port": DEFAULT_PORT, "stations": {}, "default_route": [],
    "budget": {"run_usd": 1, "day_usd": 10},
    "review": {"every_s": 1200, "command": [], "max_rescues": 2},
    "station_stop_after": 3, "git": None,
}
REPO_DIR = Path(__file__).resolve().parent.parent
GITIGNORE_LINES = ("run/", "ledger/.lock", "__pycache__/", "*.pyc", ".pytest_cache/")
ANSWER_REFUSED = "answers are given on the page"
LAUNCHER_TEMPLATE = '''#!/usr/bin/env python3
"""Launcher for this factory project, written by `factory init`.

It runs bin/factory of the install this project was made with, and uses this
project as the factory root unless FACTORY_ROOT is set. FACTORY_HOME, when set,
names another install folder.
"""

import os
import sys
from pathlib import Path

INSTALL = __INSTALL__


def main():
    """Run the install's bin/factory on the arguments; one error line if the install is gone."""
    home = Path(os.environ.get("FACTORY_HOME") or INSTALL)
    command = home / "bin" / "factory"
    if not command.is_file():
        print(f"factory: no factory install at {home}; set FACTORY_HOME", file=sys.stderr)
        return 1
    project = Path(__file__).resolve().parent.parent
    os.environ.setdefault("FACTORY_ROOT", str(project))
    os.execv(sys.executable, [sys.executable, str(command), *sys.argv[1:]])


if __name__ == "__main__":
    sys.exit(main())
'''


class CliError(Exception):
    """A user-facing error: one line on stderr, exit 1."""


def resolve_root(explicit, cwd=None):
    """--root, else FACTORY_ROOT, else the nearest parent folder with factory.json, else cwd."""
    if explicit:
        return os.path.abspath(explicit)
    env = os.environ.get("FACTORY_ROOT")
    if env:
        return os.path.abspath(env)
    here = Path(cwd or os.getcwd()).resolve()
    for folder in (here, *here.parents):
        if (folder / "factory.json").is_file():
            return str(folder)
    return str(here)


def _read_events(source):
    """Events from a file or from stdin ('-'); a list or one object, as a list of dicts."""
    try:
        text = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
    except OSError as exc:
        raise CliError(f"cannot read {source}: {exc}") from None
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise CliError(f"{source} is not JSON: {exc}") from None
    items = data if isinstance(data, list) else [data]
    if not items:
        raise CliError("no events in the input")
    for item in items:
        if not isinstance(item, dict):
            raise CliError("every event must be an object")
        if item.get("type") == "answer":
            raise CliError(ANSWER_REFUSED)
    return items


def _actor():
    """Who writes: orchestrator when FACTORY_ACTOR says so, cli when it is unset, else an error."""
    value = os.environ.get(ACTOR_ENV)
    if value is None:
        return "cli"
    if value == ACTOR_ORCHESTRATOR:
        return value
    raise CliError(f"{ACTOR_ENV} must be {ACTOR_ORCHESTRATOR} or unset, not {value!r}")


def _append(root, events):
    """Append events as the actor of this command and return how many were written."""
    by = _actor()
    try:
        return len(ledger.append(root, events, by=by))
    except ledger.LedgerError as exc:
        raise CliError(str(exc)) from None


def _only_types(events, allowed, command):
    """Refuse the whole batch when one event is not of an allowed type."""
    for event in events:
        if event.get("type") not in allowed:
            raise CliError(f"{command} takes {' or '.join(allowed)} events, not {event.get('type')!r}")


def _load_config(root):
    """factory.json as a dict, or CliError."""
    try:
        return conveyor.load_config(root)
    except ValueError as exc:
        raise CliError(str(exc)) from None


def _state(root):
    """Ledger state; a ledger error is a CliError."""
    state = ledger.load(root)
    if state["error"] is not None:
        raise CliError(f"ledger error: {state['error']}")
    return state


def _problems(root):
    """Every problem in factory.json and the ledger, as lines. Empty means OK."""
    path = Path(root, "factory.json")
    if not path.is_file():
        return [f"no factory.json in {root}"]
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"factory.json cannot be read: {exc}"]
    if not isinstance(config, dict):
        return ["factory.json must hold an object"]
    out = [f"unknown key {key!r}" for key in config if key not in CONFIG_KEYS]
    out += _budget_problems(config.get("budget"))
    out += _review_problems(config.get("review"))
    if config.get("review") is not None and not Path(root, "bin", "factory").is_file():
        out.append("no bin/factory: the orchestrator cannot run without it; init writes one")
    stations = config.get("stations") or {}
    if not isinstance(stations, dict):
        return out + ["stations must be an object"]
    for sid, spec in stations.items():
        out += _station_problems(root, sid, spec, config.get("git"))
    for sid in config.get("default_route") or []:
        if sid not in stations:
            out.append(f"unknown station {sid!r} in default_route")
    out += _git_problems(config.get("git"))
    state = ledger.load(root)
    if state["error"] is not None:
        out.append(f"ledger error: {state['error']}")
    return out


def _is_amount(value):
    """True for a number of dollars: a non-negative int or float, not a bool."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0


def _is_count(value):
    """True for a non-negative whole number, not a bool."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _budget_problems(budget):
    """Problems of the budget section. Absent or null means no caps; else an object of amounts."""
    if budget is None:
        return []
    if not isinstance(budget, dict):
        return ["budget must be an object"]
    return [f"budget.{key} must be a number"
            for key in ("run_usd", "day_usd")
            if budget.get(key) is not None and not _is_amount(budget[key])]


def _review_problems(review):
    """Problems of the review section. Absent or null means no review; else an object."""
    if review is None:
        return []
    if not isinstance(review, dict):
        return ["review must be an object"]
    out = []
    for key in ("every_s", "max_rescues", "max_every_s"):
        if key in review and not _is_count(review[key]):
            out.append(f"review.{key} must be a whole number")
    every = review.get("every_s", conveyor.DEFAULT_EVERY_S)
    if _is_count(review.get("max_every_s")) and _is_count(every) and review["max_every_s"] < every:
        out.append("review.max_every_s must not be less than review.every_s")
    command = review.get("command")
    if command is not None and not (isinstance(command, list)
                                    and all(isinstance(item, str) for item in command)):
        out.append("review.command must be a list of strings")
    return out


def _station_problems(root, sid, spec, git):
    """Problems of one station."""
    if not isinstance(spec, dict):
        return [f"station {sid} must be an object"]
    out = [f"station {sid}: unknown key {key!r}" for key in spec if key not in STATION_KEYS]
    if spec.get("kind", "script") not in STATION_KINDS:
        out.append(f"station {sid}: kind must be script, agent or human")
    if spec.get("kind") != "human" and not (spec.get("command") or spec.get("checks")
                                            or spec.get("builtin")):
        out.append(f"station {sid} has no command, checks or builtin")
    if spec.get("wip", DEFAULT_WIP) < 1:
        out.append(f"station {sid}: wip must be at least 1")
    prompt = spec.get("prompt")
    if prompt and not Path(root, prompt).is_file():
        out.append(f"station {sid}: prompt file missing: {prompt}")
    if spec.get("builtin") not in (None, "merge"):
        out.append(f"station {sid}: builtin must be merge")
    if "commit" in spec:
        out += _commit_problems(sid, spec, git)
    return out


def _commit_problems(sid, spec, git):
    """Problems of a station's commit setting: a bool, on a station that is not human, with git on."""
    if not isinstance(spec["commit"], bool):
        return [f"station {sid}: commit must be true or false"]
    if spec.get("kind") == "human":
        return [f"station {sid}: commit does not apply to a human station"]
    if git is None:
        return [f"station {sid}: commit needs git; factory.json has no git section"]
    return []


def _git_problems(git):
    """Problems of the git section (null is allowed)."""
    if git is None:
        return []
    if not isinstance(git, dict) or not git.get("base") or not git.get("integration"):
        return ["git must be null or hold base and integration"]
    if git["integration"] in gitwork.PROTECTED_BRANCHES:
        return [f"git integration branch cannot be {git['integration']}"]
    if git["integration"] == git["base"]:
        return ["git integration branch must differ from base"]
    return []


def _warnings(config):
    """Settings that run but are risky, as lines. Empty when there are none."""
    out = []
    for sid, spec in (config.get("stations") or {}).items():
        if isinstance(spec, dict) and spec.get("on_fail") and spec.get("retries", DEFAULT_RETRIES) == 0:
            out.append(f"warning: station {sid} has on_fail but retries 0; "
                       "a failed check stops the unit instead of sending it back")
    return out


def _cap(fixed, sections, limit, keep=()):
    """Fixed lines, then the sections; each section is cut so the total stays within limit.

    Sections whose index is in keep are cut only when no other section has lines left.
    """
    room = limit - len(fixed)
    shown = [list(lines) for _label, lines in sections]
    cut = [0] * len(sections)

    def total():
        return sum(len(part) + (1 if cut[i] else 0) for i, part in enumerate(shown))

    while total() > room:
        open_ = [k for k in range(len(shown)) if shown[k] and k not in keep]
        if not open_:
            open_ = [k for k in range(len(shown)) if shown[k]]
        if not open_:
            break
        longest = max(open_, key=lambda k: len(shown[k]))
        shown[longest].pop()
        cut[longest] += 1
    out = list(fixed)
    for i, (label, _lines) in enumerate(sections):
        out += shown[i]
        if cut[i]:
            out.append(f"... {cut[i]} more {label} not shown")
    return out


def _last_text_line(text):
    """Last non-empty line of a text, stripped; "" when there is none."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _tail_last(check):
    """Last non-empty line of a check's tail."""
    return _last_text_line(check.get("tail"))


def _last_run(state, unit_id):
    """The newest run of a unit, or None."""
    runs = [run for run in state["runs"] if run["unit"] == unit_id]
    return runs[-1] if runs else None


def _attention_lines(state):
    """One line per open loop, or "attention: none"; capped at ATTENTION_LINES."""
    loops = attention.open_loops(state)
    if not loops:
        return ["attention: none"]
    lines = [f"attention {loop['kind']} {loop['id']}: {loop['text']}" for loop in loops]
    return _cap([], [("attention lines", lines)], ATTENTION_LINES)


def _status_lines(state, config):
    """The lines of the status command."""
    units = state["units"]
    left = [u for u in units if u["state"] not in ("done", "dropped")]
    counts = {}
    for unit in units:
        counts[unit["state"]] = counts.get(unit["state"], 0) + 1
    fixed = [f"units: {len(left)} left of {len(units)}",
             "states: " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "none")]
    fixed += _attention_lines(state)
    stations = []
    for sid, spec in (config.get("stations") or {}).items():
        busy = sum(1 for u in units if u["state"] == "working" and _station_of(u) == sid)
        queue = sum(1 for u in units if u["state"] == "ready" and _station_of(u) == sid)
        wip = spec.get("wip", DEFAULT_WIP)
        paused = (state["stations"].get(sid) or {}).get("paused") is True
        stations.append(f"{sid}: busy {busy}/{wip}, queue {queue}" + (", paused" if paused else ""))
    stopped = []
    for unit in units:
        if unit["state"] != "stopped":
            continue
        last = unit.get("last_fail") or {}
        run = _last_run(state, unit["id"])
        station = last.get("station") or _station_of(unit)
        names = ", ".join(c["name"] for c in last.get("checks") or []) or "none"
        tail = _tail_last(last["checks"][0]) if last.get("checks") else _last_text_line(last.get("note"))
        stopped.append(f"stopped {unit['id']} at {station} run {run['run'] if run else '-'}: "
                       f"rescues {unit['rescues']}, failed checks {names}, "
                       f"last line '{tail}', retry note {unit.get('goto_note') or '-'}")
    asks = [f"ask {a['id']}: {a['title']}" for a in state["asks"] if a["state"] == "open"]
    answered = _answered_lines(state)
    paused = [f"paused {sid}: {info.get('reason') or ''}"
              for sid, info in state["stations"].items() if info.get("paused") is True]
    sections = [("answered asks", answered), ("stations", stations), ("stopped units", stopped),
                ("open asks", asks), ("paused stations", paused)]
    return _cap(fixed, sections, STATUS_LINES, keep=(0,))


def _answered_lines(state):
    """One line per answered ask the orchestrator still has to act on: every text ask, and every
    ask whose unit is stopped. A closed ask is not listed. The newest answer is used."""
    stopped = {u["id"] for u in state["units"] if u["state"] == "stopped"}
    notes = {}
    for decision in state["decisions"]:
        notes.setdefault(decision["ask"], decision.get("note") or "")
    lines = []
    for ask in state["asks"]:
        if ask["state"] != "answered":
            continue
        if ask["kind"] != "text" and ask["unit"] not in stopped:
            continue
        note = notes.get(ask["id"], "")
        if ask["kind"] == "text":
            label = note
            extra = ""
        else:
            label = ask["answer"]
            if ask["kind"] == "choice":
                label = next((o["label"] for o in ask["options"] if o["id"] == ask["answer"]), label)
            extra = f" ({note})" if note else ""
        unit = f" for {ask['unit']}" if ask["unit"] else ""
        lines.append(f"answered {ask['id']}{unit}: {label}{extra}")
    return lines


def _station_of(unit):
    """The station a unit is at, or None when it is done or dropped."""
    route, step = unit["route"], unit["step"]
    return route[step] if step < len(route) else None


def _next_lines(state, config):
    """What would start now, then the reason for every other unit left."""
    picks = schedule.pick(state, config, time.time())
    picked = {p["unit"] for p in picks}
    fixed = [f"would start {p['unit']} at {p['station']}" for p in picks]
    if not fixed:
        fixed = ["nothing would start now"]
    others = []
    for unit in state["units"]:
        if unit["id"] in picked or unit["state"] in ("done", "dropped"):
            continue
        others.append(f"{unit['id']}: {schedule.blocked_reason(unit, state, config)}")
    return _cap(fixed, [("units", others)], NEXT_LINES)


def launcher_text(install):
    """The bin/factory launcher of a project, pointing at the install folder."""
    return LAUNCHER_TEMPLATE.replace("__INSTALL__", repr(str(install)))


def cmd_init(args):
    """Write factory.json, agents/, the ledger folder, bin/factory and the .gitignore lines."""
    target = Path(args.path).resolve()
    if (target / "factory.json").exists():
        raise CliError(f"{target / 'factory.json'} exists; not overwriting")
    launcher = target / "bin" / "factory"
    if launcher.exists():
        raise CliError(f"{launcher} exists; not overwriting")
    target.mkdir(parents=True, exist_ok=True)
    config = dict(STUB_CONFIG, name=target.name)
    source = REPO_DIR / "factory.json"
    if source.is_file():
        config = json.loads(source.read_text(encoding="utf-8"))
    (target / "factory.json").write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    agents_src = REPO_DIR / "agents"
    agents_dst = target / "agents"
    if agents_src.is_dir() and not agents_dst.exists():
        shutil.copytree(agents_src, agents_dst)
    agents_dst.mkdir(exist_ok=True)
    (target / "ledger").mkdir(exist_ok=True)
    Path(target, "ledger", "ledger.jsonl").touch(exist_ok=True)
    launcher.parent.mkdir(exist_ok=True)
    launcher.write_text(launcher_text(REPO_DIR), encoding="utf-8")
    launcher.chmod(0o755)
    gi = target / ".gitignore"
    have = gi.read_text(encoding="utf-8").splitlines() if gi.exists() else []
    add = [line for line in GITIGNORE_LINES if line not in have]
    if add:
        with open(gi, "a", encoding="utf-8") as handle:
            handle.write("\n".join(add) + "\n")
    print(f"initialised {target}")
    return 0


def cmd_run(args, root):
    """Check the config, then run the line."""
    problems = _problems(root)
    if problems:
        for line in problems:
            print(line)
        return 1
    return conveyor.Conveyor(root).run(until_idle=args.until_idle, once=args.once)


def cmd_serve(args, root):
    """Serve the dashboard for this root until Ctrl-C. The line does not run."""
    server.serve(root)
    return 0


def cmd_kaizen(args, root):
    """Print the plain-text flow facts from factory.metrics."""
    text = metrics.kaizen(_state(root), _load_config(root), datetime.now(timezone.utc))
    print(text)
    return 0


def _together(root, port):
    """Run the line in a thread and serve the dashboard here until Ctrl-C."""
    line = conveyor.Conveyor(root)
    worker = threading.Thread(target=line.run, daemon=True)
    worker.start()
    try:
        server.serve(root, port)
    finally:
        line.stopping = True
        worker.join()
    return 0


def cmd_up(args, root):
    """Check the root, then run the line and the dashboard together."""
    problems = _problems(root)
    if problems:
        for line in problems:
            print(line)
        return 1
    return _together(root, args.port)


def demo_folder(parent=None):
    """A new temporary copy of examples/demo with its units added; returns its path."""
    target = Path(tempfile.mkdtemp(prefix="factory-demo-", dir=parent)) / "demo"
    shutil.copytree(DEMO_DIR, target)
    _append(str(target), _read_events(str(target / "units.json")))
    return str(target)


def cmd_demo(args, root):
    """Run the demo line in a new temporary folder, with its dashboard."""
    target = demo_folder()
    print(f"demo folder {target}", flush=True)
    return _together(target, args.port)


def cmd_status(args, root):
    """Print the status summary, or one line of JSON with --json."""
    state = _state(root)
    config = _load_config(root)
    if args.json:
        print(json.dumps({"seq": state["seq"], "units": len(state["units"]),
                          "stopped": [u["id"] for u in state["units"] if u["state"] == "stopped"],
                          "open_asks": [a["id"] for a in state["asks"] if a["state"] == "open"],
                          "paused": [s for s, i in state["stations"].items()
                                     if i.get("paused") is True],
                          "cost_today": state["cost_today"]}))
        return 0
    for line in _status_lines(state, config):
        print(line)
    return 0


def cmd_next(args, root):
    """Print what would start now and why each other unit waits."""
    state = _state(root)
    config = _load_config(root)
    for line in _next_lines(state, config):
        print(line)
    return 0


def cmd_check(args, root):
    """Validate factory.json and the ledger; warnings print before OK."""
    problems = _problems(root)
    if problems:
        for line in problems:
            print(line)
        return 1
    for line in _warnings(_load_config(root)):
        print(line)
    print("OK")
    return 0


def _given(args, names):
    """The --flags among names that were given on the command line."""
    return [f"--{name.replace('_', '-')}" for name in names
            if getattr(args, name, None) not in (None, [])]


def _add_event(args):
    """The goal or unit event of the one-line add form; CliError names the first wrong flag."""
    if args.source == "goal":
        allowed, required = ("id", "title", "priority"), ("id", "title")
    else:
        allowed, required = ("id", "goal", "title", "brief", "route", "needs", "priority"), \
            ("id", "goal", "title", "brief")
    names = ("id", "goal", "title", "brief", "route", "needs", "priority")
    wrong = [flag for flag in _given(args, names) if flag[2:].replace("-", "_") not in allowed]
    if wrong:
        raise CliError(f"add {args.source} does not take {' '.join(wrong)}")
    for name in required:
        if getattr(args, name) is None:
            raise CliError(f"add {args.source} needs --{name}")
    if args.source == "goal":
        priority = DEFAULT_PRIORITY if args.priority is None else args.priority
        return {"type": "goal", "id": args.id, "title": args.title, "priority": priority}
    event = {"type": "unit", "id": args.id, "goal": args.goal, "title": args.title,
             "brief": args.brief}
    if args.needs is not None:
        event["needs"] = list(args.needs)
    if args.route is not None:
        event["route"] = args.route.split(",")
    if args.priority is not None:
        event["priority"] = args.priority
    return event


def _title_key(title):
    """A title with case and runs of spaces ignored; "" when the title is not a string."""
    if not isinstance(title, str):
        return ""
    return " ".join(title.lower().split())


def _look_alike_notes(state, events):
    """A note line for each new unit whose title matches a unit that is not dropped.

    A unit whose id already exists is an update and gets no note.
    """
    known = {u["id"] for u in state["units"]}
    live = [u for u in state["units"] if u["state"] != "dropped"]
    notes = []
    for event in events:
        key = _title_key(event.get("title"))
        if event.get("type") != "unit" or event.get("id") in known or not key:
            continue
        for other in live:
            if other["id"] != event["id"] and _title_key(other.get("title")) == key:
                notes.append(f"note: {event['id']} looks like {other['id']} ({other['state']}): "
                             "drop one if it is the same work")
    return notes


def cmd_add(args, root):
    """Append goal and unit events: the one-line forms, a JSON file or stdin; other events refuse."""
    if args.source in ADD_TYPES:
        events = [_add_event(args)]
    elif args.source is None:
        raise CliError("add needs goal or unit with its flags, a JSON file, or -")
    else:
        flags = _given(args, ("id", "goal", "title", "brief", "route", "needs", "priority"))
        if flags:
            raise CliError(f"add takes a JSON file or the flags, not both: {' '.join(flags)}")
        events = _read_events(args.source)
    _only_types(events, ADD_TYPES, "add")
    notes = _look_alike_notes(_state(root), events)
    written = _append(root, events)
    print(f"added {written} event(s)")
    for line in notes:
        print(line)
    return 0


def _ask_event(args):
    """The ask event of the one-line ask form; CliError names the first missing or wrong flag."""
    for name in ("id", "title", "question", "kind"):
        if getattr(args, name) is None:
            raise CliError(f"ask needs --{name}, or a JSON file or - instead")
    if args.kind not in ASK_KINDS:
        raise CliError(f"--kind must be approve, choice or text, not {args.kind!r}")
    options = []
    for item in args.options or []:
        option_id, sep, label = item.partition("=")
        if not sep or not option_id:
            raise CliError(f"--option must be id=label, not {item!r}")
        options.append({"id": option_id, "label": label})
    event = {"type": "ask", "id": args.id, "title": args.title, "question": args.question,
             "kind": args.kind, "options": options, "files": list(args.files or []),
             "unit": args.unit}
    if args.recommend is not None:
        event["recommend"] = args.recommend
    return event


def _unserved_files(root, events):
    """The first named file of the asks that the dashboard would not serve, as a CliError message.

    Uses the dashboard's own rule (server.preview_file) on the batch's ask and its files.
    Files that are not a list are left to the schema check, which refuses them.
    """
    for event in events:
        ask_id, names = event.get("id"), event.get("files") or []
        if not isinstance(names, list):
            continue
        for name in names:
            if not isinstance(ask_id, str) or not isinstance(name, str):
                return f"ask {ask_id!r}: file {name!r} cannot be served"
            fake = {"asks": [{"id": ask_id, "files": names}]}
            if server.preview_file(root, fake, ask_id, name) is None:
                return (f"ask {ask_id}: file {name} is not served; "
                        f"expected at ledger/files/{ask_id}/{name}")
    return None


def cmd_ask(args, root):
    """Open asks: the one-line form, a JSON file or stdin; any other event refuses the batch."""
    if args.source is None:
        events = [_ask_event(args)]
    else:
        flags = _given(args, ("id", "title", "question", "kind", "options", "recommend",
                              "unit", "files"))
        if flags:
            raise CliError(f"ask takes a JSON file or the flags, not both: {' '.join(flags)}")
        events = _read_events(args.source)
        for event in events:
            event.setdefault("type", "ask")
    _only_types(events, ("ask",), "ask")
    problem = _unserved_files(root, events)
    if problem is not None:
        raise CliError(problem)
    written = _append(root, events)
    print(f"opened {written} ask(s)")
    return 0


def _max_rescues(config):
    """The rescue limit from factory.json's review section, else the default."""
    review = config.get("review")
    if not isinstance(review, dict):
        return DEFAULT_MAX_RESCUES
    return review.get("max_rescues", DEFAULT_MAX_RESCUES)


def _check_rescue_limit(root, unit_id):
    """Refuse an orchestrator retry once the unit has used up its rescues."""
    limit = _max_rescues(_load_config(root))
    unit = next((u for u in _state(root)["units"] if u["id"] == unit_id), None)
    if unit is not None and unit["rescues"] >= limit:
        raise CliError(RESCUE_LIMIT)


def cmd_retry(args, root):
    """Retry a unit from a step, with a note. The orchestrator is refused past the rescue limit."""
    if _actor() == ACTOR_ORCHESTRATOR:
        _check_rescue_limit(root, args.unit)
    event = {"type": "unit_retry", "id": args.unit, "note": args.note, "from_step": args.from_step}
    _append(root, [event])
    print(f"retry {args.unit}")
    return 0


def cmd_drop(args, root):
    """Drop a unit, with a note."""
    _append(root, [{"type": "unit_drop", "id": args.unit, "note": args.note}])
    print(f"dropped {args.unit}")
    return 0


def cmd_close(args, root):
    """Close an ask with an outcome."""
    _append(root, [{"type": "ask_close", "ask": args.ask, "outcome": args.outcome}])
    print(f"closed {args.ask}")
    return 0


def cmd_pause(args, root):
    """Pause a station with a reason."""
    _append(root, [{"type": "station", "id": args.station, "paused": True, "reason": args.reason}])
    print(f"paused {args.station}")
    return 0


def cmd_resume(args, root):
    """Resume a paused station."""
    _append(root, [{"type": "station", "id": args.station, "paused": False, "reason": None}])
    print(f"resumed {args.station}")
    return 0


def cmd_wait(args, root):
    """Print the events after now, of the given types; exit 3 when the timeout passes first."""
    types = [t for t in (args.types or "").split(",") if t] or None
    seq = _state(root)["seq"]
    found = ledger.wait(root, seq, types, args.timeout)
    if not found:
        return 3
    for event in found:
        print(json.dumps(event, separators=(",", ":")))
    return 0


COMMANDS = {
    "run": cmd_run, "serve": cmd_serve, "up": cmd_up, "demo": cmd_demo,
    "kaizen": cmd_kaizen, "status": cmd_status,
    "next": cmd_next, "check": cmd_check, "add": cmd_add, "ask": cmd_ask,
    "retry": cmd_retry, "drop": cmd_drop, "close": cmd_close, "pause": cmd_pause,
    "resume": cmd_resume, "wait": cmd_wait,
}


class _Parser(argparse.ArgumentParser):
    """A usage error is one CliError line, not argparse's usage block."""

    def error(self, message):
        raise CliError(message)


def build_parser():
    """The argument parser; --root works before or after the command."""
    common = _Parser(add_help=False)
    common.add_argument("--root", default=argparse.SUPPRESS, help="factory folder")
    parser = _Parser(prog="factory")
    parser.add_argument("--root", default=None, help="factory folder")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name, **kwargs):
        return sub.add_parser(name, parents=[common], **kwargs)

    init = add("init")
    init.add_argument("path")
    run = add("run")
    group = run.add_mutually_exclusive_group()
    group.add_argument("--once", action="store_true")
    group.add_argument("--until-idle", dest="until_idle", action="store_true")
    add("serve")
    for name in ("up", "demo"):
        cmd = add(name)
        cmd.add_argument("--port", type=int, default=None, help="dashboard port")
    add("kaizen")
    status = add("status")
    status.add_argument("--json", action="store_true")
    add("next")
    add("check")
    ask_cmd = add("ask", help="open an ask: a JSON file, -, or the one-line flags")
    ask_cmd.add_argument("source", nargs="?", default=None, help="JSON file, or - for stdin")
    ask_cmd.add_argument("--id")
    ask_cmd.add_argument("--title")
    ask_cmd.add_argument("--question")
    ask_cmd.add_argument("--kind", help="approve, choice or text")
    ask_cmd.add_argument("--option", dest="options", action="append", metavar="ID=LABEL")
    ask_cmd.add_argument("--recommend")
    ask_cmd.add_argument("--unit")
    ask_cmd.add_argument("--file", dest="files", action="append", metavar="PATH")
    add_cmd = add("add", help="add goal or unit events: a JSON file, -, or goal/unit with flags")
    add_cmd.add_argument("source", nargs="?", default=None,
                         help="JSON file, - for stdin, or goal or unit")
    add_cmd.add_argument("--id")
    add_cmd.add_argument("--goal")
    add_cmd.add_argument("--title")
    add_cmd.add_argument("--brief")
    add_cmd.add_argument("--route", help="comma-separated stations")
    add_cmd.add_argument("--need", dest="needs", action="append", metavar="unit:ID|ask:ID")
    add_cmd.add_argument("--priority", type=int, default=None)
    retry = add("retry")
    retry.add_argument("unit")
    retry.add_argument("--note", required=True)
    retry.add_argument("--from-step", dest="from_step", type=int, default=None)
    drop = add("drop")
    drop.add_argument("unit")
    drop.add_argument("--note", required=True)
    close = add("close")
    close.add_argument("ask")
    close.add_argument("--outcome", required=True)
    pause = add("pause")
    pause.add_argument("station")
    pause.add_argument("--reason", required=True)
    resume = add("resume")
    resume.add_argument("station")
    wait = add("wait")
    wait.add_argument("--timeout", type=float, default=DEFAULT_WAIT_S)
    wait.add_argument("--types", default="")
    return parser


def main(argv=None):
    """Run one command; return the exit code."""
    try:
        args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
        if args.command == "init":
            return cmd_init(args)
        root = resolve_root(args.root)
        return COMMANDS[args.command](args, root)
    except CliError as exc:
        print(f"factory: {exc}", file=sys.stderr)
        return 1
    except (ledger.LedgerError, gitwork.GitError, ValueError, OSError) as exc:
        print(f"factory: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
