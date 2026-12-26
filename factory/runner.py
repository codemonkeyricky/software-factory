"""Runs one step of one unit: a station's command, then its checks."""

import json
import os
import re
import signal
import subprocess
import threading
import time

TAIL_CHARS = 2000
NOTE_CHARS = 20000  # the ledger's limit for a note
NAME_CHARS = 300  # the ledger's limit for a check name
PROGRESS_EVERY_S = 2.0
KILL_GRACE_S = 5.0
PROGRESS_RE = re.compile(r"FACTORY-PROGRESS ([0-9]+)/([0-9]+)(?: (.*))?$")
NOT_RUN_OUT_OF_TIME = "not run: out of time"  # the tail of a check cut off by the deadline
NOT_RUN_STOPPED = "not run: conveyor stopped"  # the tail of a check that halt() stopped
TIMED_OUT = "timed out"
STOPPED_NOTE = "conveyor stopped"


def run_step(root, config, unit, station, run, on_progress, worktree=None, on_start=None,
             halt=None):
    """Run one station for one unit and return {"result","checks","cost_usd","note"}.

    halt() is checked before each process starts; once it is true nothing new starts
    and the step is lost.
    """
    root = os.fspath(root)
    cwd = root if worktree is None else os.fspath(worktree)
    spec = config.get("stations", {}).get(station)
    if spec is None:
        return _result("fail", note=f"unknown station {station}")
    if not os.path.isdir(cwd):
        return _result("fail", note=f"worktree missing: {cwd}")
    agent = spec.get("kind") == "agent"
    command = spec.get("command") or []
    prompt_file = ""
    if agent:
        if not os.path.isfile(os.path.join(root, spec.get("prompt") or "")):
            return _result("fail", note=f"prompt file missing: {spec.get('prompt')}")
        if not command:
            return _result("fail", note="agent station has no command")
        prompt_text = _build_prompt(os.path.join(root, spec["prompt"]), unit)
        prompt_file = _write_text(os.path.join(root, "run", "prompts", f"{run}.md"), prompt_text)
    unit_id = unit["id"]
    extra = {
        "FACTORY_RUN": run,
        "FACTORY_STATION": station,
        "FACTORY_PARAMS": json.dumps(unit.get("params") or {}),
    }
    env = _child_env(root, unit_id, extra)
    values = {"unit": unit_id, "root": root, "worktree": cwd, "prompt_file": prompt_file}
    log_path = os.path.join(root, "run", "logs", f"{run}.log")
    deadline = time.monotonic() + spec.get("timeout_s", 1800)
    report = _report(on_start)
    throttle = _Throttle(on_progress)
    stdout_lines = []

    def on_line(stream, line):
        progress = _progress(line)
        if progress is not None:
            throttle.offer(progress)
        elif agent and stream == "stdout":
            stdout_lines.append(line)

    cost, agent_text, is_error = 0.0, None, False
    if halt is not None and halt():
        return _result("lost", note=STOPPED_NOTE)
    if command:
        stdin_text = _read_text(prompt_file) if agent else None
        out = _run_process(_subst(command, values), cwd, env, deadline, log_path,
                           "command", on_line, report, stdin_text)
        throttle.flush()
        if agent:
            cost, agent_text, is_error = _agent_output(stdout_lines)
            if agent_text is not None:
                _write_text(os.path.join(root, "run", "results", f"{run}.txt"), agent_text)
        if out["error"]:
            return _result("fail", note=out["error"], cost=cost)
        if out["timed_out"]:
            return _result("fail", note="timed out", cost=cost)
        if out["rc"] != 0:
            return _result("fail", note=_exit_note(out), cost=cost)
    checks, checks_timed_out = _run_check_list(
        spec.get("checks") or [], cwd, root, unit_id, log_path, deadline, env, report, halt)
    if _stopped(checks):
        return _result("lost", note=STOPPED_NOTE, checks=checks, cost=cost)
    return _verdict(checks, checks_timed_out, is_error, _blocked_line(agent_text), cost)


def run_checks(checks, cwd, root, unit_id, log_path, deadline=None, env=None, on_start=None,
               halt=None):
    """Run checks in order and return one result per check.

    A check that is cut off or never started (deadline passed, or halt() true) has ok false
    and a tail saying why. on_start(pid, pid_start) is called for each check process as it starts.
    """
    root = os.fspath(root)
    if env is None:
        env = _child_env(root, unit_id, {})
    results, _timed_out = _run_check_list(
        checks, os.fspath(cwd), root, unit_id, log_path, deadline, env, _report(on_start), halt)
    return results


def stopped_checks(checks):
    """True when some check did not run because the conveyor was stopping."""
    return _stopped(checks)


def kill_group(pid, pid_start):
    """Kill the process group led by pid, only if pid is still the process pid_start named."""
    if pid_start is None or _proc_start(pid) != pid_start:
        return False
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        return False
    return True


def _result(result, note="", checks=None, cost=0.0):
    """Build the step result dict, with its text cut to the ledger's limits."""
    return fit_end({"result": result, "checks": checks or [], "cost_usd": float(cost),
                    "note": note})


def fit_end(end):
    """Return a copy of a step result with the note, check names and tails cut to the ledger's limits."""
    checks = [dict(c, name=str(c.get("name", ""))[:NAME_CHARS],
                   tail=str(c.get("tail", ""))[-TAIL_CHARS:]) for c in end.get("checks") or []]
    return dict(end, note=str(end.get("note") or "")[:NOTE_CHARS], checks=checks)


def _verdict(checks, timed_out, is_error, blocked, cost):
    """Combine the agent output and the check results into the step result."""
    failed = [c["name"] for c in checks if not c["ok"]]
    if timed_out:
        note = "timed out"
    elif is_error:
        note = "agent reported an error"
    elif blocked:
        note = blocked
    elif failed:
        note = f"check {failed[0]} failed"
    else:
        note = ""
    bad = timed_out or is_error or bool(blocked) or bool(failed)
    return _result("fail" if bad else "pass", note=note, checks=checks, cost=cost)


def _child_env(root, unit_id, extra):
    """The current environment plus the FACTORY_* variables for a child."""
    env = dict(os.environ)
    env["FACTORY_ROOT"] = root
    env["FACTORY_UNIT"] = unit_id
    env.update(extra)
    return env


def _subst(argv, values):
    """Replace each {name} placeholder inside every argv item."""
    out = []
    for item in argv:
        for key, value in values.items():
            item = item.replace("{" + key + "}", value)
        out.append(item)
    return out


def _progress(line):
    """Parse a FACTORY-PROGRESS line into (done, total, note), or None when it is bad."""
    match = PROGRESS_RE.match(line)
    if match is None:
        return None
    done, total = int(match[1]), int(match[2])
    if total == 0 or done > total:
        return None
    return done, total, match[3] or ""


class _Throttle:
    """Passes progress on at most once per PROGRESS_EVERY_S and keeps the newest value for flush."""

    def __init__(self, emit):
        self.emit = emit
        self.last = None
        self.pending = None

    def offer(self, value):
        """Send value now if the rate limit allows, else keep it as pending."""
        now = time.monotonic()
        if self.last is None or now - self.last >= PROGRESS_EVERY_S:
            self._send(value, now)
        else:
            self.pending = value

    def flush(self):
        """Send the pending value, if any, so the last progress is always delivered."""
        if self.pending is not None:
            self._send(self.pending, time.monotonic())

    def _send(self, value, now):
        """Emit value and start the rate-limit window."""
        self.pending = None
        self.last = now
        if self.emit is not None:
            self.emit(*value)


def _report(on_start):
    """Wrap on_start so each process started by _run_process is reported as (pid, pid_start)."""
    if on_start is None:
        return None

    def call(pid):
        on_start(pid, _proc_start(pid))

    return call


def _run_check_list(checks, cwd, root, unit_id, log_path, deadline, env, on_start, halt=None):
    """Run checks in order and return (results, timed_out): one result per check.

    Once a check cannot run (the deadline passed, or halt() is true) or is cut off by the
    deadline, the rest are recorded as not run, each with ok false and a tail saying why.
    """
    results = []
    values = {"unit": unit_id, "root": root, "worktree": cwd}
    cut = None
    for check in checks:
        name = check.get("name", "")
        if cut is None:
            if halt is not None and halt():
                cut = NOT_RUN_STOPPED
            elif deadline is not None and time.monotonic() >= deadline:
                cut = NOT_RUN_OUT_OF_TIME
        if cut is not None:
            results.append({"name": name, "ok": False, "exit": None, "seconds": 0.0, "tail": cut})
            continue
        argv = _subst(check.get("command") or [], values)
        out = _run_process(argv, cwd, env, deadline, log_path, f"check {name}", None, on_start)
        tail = out["tail"]
        if out["timed_out"]:
            tail = f"{tail}\n{TIMED_OUT}"
            cut = NOT_RUN_OUT_OF_TIME
        results.append({
            "name": name,
            "ok": out["rc"] == 0,
            "exit": out["rc"],
            "seconds": round(out["seconds"], 3),
            "tail": tail[-TAIL_CHARS:],
        })
    timed_out = cut == NOT_RUN_OUT_OF_TIME
    return results, timed_out


def _stopped(checks):
    """True when a check result says it did not run because the conveyor was stopping."""
    return any(check.get("tail") == NOT_RUN_STOPPED for check in checks)


def _run_process(argv, cwd, env, deadline, log_path, label, on_line, on_start, stdin_text=None):
    """Run argv in its own process group, log its output and return the outcome."""
    started = time.monotonic()
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as log:
        log.write(f"\n== {label}: {' '.join(argv)}\n")
        if not argv:
            return _failed_start("no command", started)
        try:
            proc = subprocess.Popen(
                argv, cwd=cwd, env=env,
                stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=True, text=True, errors="replace", bufsize=1)
        except OSError as exc:
            note = _start_note(argv, exc)
            log.write(note + "\n")
            return _failed_start(note, started)
        if on_start is not None:
            on_start(proc.pid)
        lock = threading.Lock()
        state = {"tail": "", "last": ""}
        readers = [
            threading.Thread(target=_pump, args=(name, stream, log, lock, state, on_line), daemon=True)
            for name, stream in (("stdout", proc.stdout), ("stderr", proc.stderr))
        ]
        for reader in readers:
            reader.start()
        if stdin_text is not None:
            threading.Thread(target=_feed, args=(proc.stdin, stdin_text), daemon=True).start()
        try:
            rc, timed_out = _wait(proc, deadline)
        except BaseException:
            _signal_group(proc.pid, signal.SIGKILL)
            proc.wait()
            raise
        for reader in readers:
            reader.join(KILL_GRACE_S)
    return {"rc": rc, "timed_out": timed_out, "error": None, "tail": state["tail"],
            "last": state["last"], "seconds": time.monotonic() - started}


def _failed_start(note, started):
    """Outcome for a command that never ran."""
    return {"rc": None, "timed_out": False, "error": note, "tail": note, "last": note,
            "seconds": time.monotonic() - started}


def _start_note(argv, exc):
    """A clear note for a command that could not start."""
    if isinstance(exc, FileNotFoundError):
        return f"command not found: {argv[0]}"
    return f"cannot start {argv[0]}: {exc.strerror or exc}"


def _pump(name, stream, log, lock, state, on_line):
    """Read one output stream line by line into the log, the tail and on_line."""
    for raw in stream:
        line = raw.rstrip("\r\n")
        with lock:
            log.write(line + "\n")
            state["tail"] = (state["tail"] + line + "\n")[-TAIL_CHARS:]
            if line.strip():
                state["last"] = line.strip()
            if on_line is not None:
                on_line(name, line)
    stream.close()


def _feed(stream, text):
    """Write text to a child's stdin and close it; a child that exits early is fine.

    A failed write leaves buffered bytes behind. Closing the stream here, and
    ignoring the error it raises again, stops the garbage collector from
    flushing into the closed pipe later and printing a BrokenPipe warning.
    """
    try:
        stream.write(text)
    except (OSError, ValueError):
        pass
    try:
        stream.close()
    except (OSError, ValueError):
        pass


def _wait(proc, deadline):
    """Wait for the leader until the deadline, then clear its group. Returns (rc, timed_out)."""
    timed_out = False
    try:
        proc.wait(timeout=_remaining(deadline))
    except subprocess.TimeoutExpired:
        timed_out = True
        _signal_group(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=KILL_GRACE_S)
        except subprocess.TimeoutExpired:
            pass
    _signal_group(proc.pid, signal.SIGKILL)
    rc = proc.wait()
    return (None if timed_out else rc), timed_out


def _remaining(deadline):
    """Seconds left until the deadline, or None for no deadline."""
    return None if deadline is None else max(0.0, deadline - time.monotonic())


def _signal_group(pid, sig):
    """Send sig to the process group led by pid; a group that is gone is fine."""
    try:
        os.killpg(pid, sig)
    except OSError:
        pass


def _proc_start(pid):
    """Field 22 (start time) of /proc/<pid>/stat, or None when the process is gone."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return None
    rest = text[text.rindex(")") + 2:].split()
    return rest[19] if len(rest) > 19 else None


def _exit_note(out):
    """Note for a command that exited non-zero."""
    if out["last"]:
        return f"command exited {out['rc']}: {out['last']}"
    return f"command exited {out['rc']}"


def _agent_output(lines):
    """Read cost, result text and is_error from an agent's stdout. Unreadable output costs 0."""
    text = "\n".join(lines).strip()
    obj = _json_object(text)
    if obj is None:
        return 0.0, None, False
    cost = obj.get("total_cost_usd")
    if isinstance(cost, bool) or not isinstance(cost, (int, float)):
        cost = 0.0
    result = obj.get("result")
    return float(cost), (result if isinstance(result, str) else None), obj.get("is_error") is True


def _json_object(text):
    """Parse text as a JSON object, or its last non-empty line; None when neither works."""
    candidates = [text] + [line for line in text.splitlines()[-1:] if line.strip()]
    for candidate in candidates:
        try:
            obj = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _blocked_line(text):
    """The last non-empty line of an agent result when it says BLOCKED or VERDICT: FAIL."""
    if not text:
        return None
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if lines and lines[-1].startswith(("BLOCKED:", "VERDICT: FAIL")):
        return lines[-1]
    return None


def _build_prompt(station_prompt_path, unit):
    """Station prompt, then the unit's title and brief, then last failure and goto note."""
    with open(station_prompt_path, encoding="utf-8") as fh:
        parts = [fh.read().rstrip()]
    parts.append(f"# Unit: {unit.get('title') or ''}\n\n{unit.get('brief') or ''}".rstrip())
    last = unit.get("last_fail")
    if last:
        detail = "\n".join(
            f"Check {check.get('name')} failed:\n{check.get('tail') or ''}"
            for check in last.get("checks") or [])
        parts.append(f"# Last failure\n\nStation: {last.get('station')}\n"
                     f"Note: {last.get('note') or ''}\n\n{detail}".rstrip())
    if unit.get("goto_note"):
        parts.append(f"# Note\n\n{unit['goto_note']}")
    return "\n\n".join(parts) + "\n"


def _write_text(path, text):
    """Write text to path, creating folders; returns path."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


def _read_text(path):
    """Read a UTF-8 text file."""
    with open(path, encoding="utf-8") as fh:
        return fh.read()
