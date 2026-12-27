"""The conveyor: one loop that decides, and worker threads that run the steps.

The main thread makes every decision and writes every step end, review and
human batch. Workers run station commands and merges, and hand their results
back through a queue. ledger.append is locked, so on_start and on_progress may
append from a worker.
"""

import fcntl
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from factory import attention, gitwork, ledger, runner, schedule

SLEEP_S = 1.0
POLL_S = 0.2
HEARTBEAT_S = 5.0
REVIEW_TIMEOUT_S = 900
REVIEW_GAP_S = 60
STOP_JOIN_S = 10
SUMMARY_CHARS = 200
DEFAULT_EVERY_S = 1200
DEFAULT_MAX_EVERY_S = 14400
FAILURE_LIMIT = 3  # trailing failed reviews after which a held-back review no longer counts as waiting
STEP_TIMEOUT_S = 1800  # a station's timeout_s when it has none; merge checks use it too


def load_config(root):
    """Return factory.json under root as a dict; raise ValueError when it cannot be read."""
    path = Path(root) / "factory.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read {path}: {exc}") from None
    if not isinstance(data, dict):
        raise ValueError(f"{path} must hold a JSON object")
    return data


def _say(text):
    """Print one short line for the operator."""
    print(text, flush=True)


def _epoch(stamp):
    """Seconds since the epoch of a ledger time such as 2026-12-26T10:00:00Z."""
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def _new_run():
    """A unique run id that fits the id pattern."""
    return "run-" + uuid.uuid4().hex[:12]


def _fail_end(note):
    """The end of a step that failed before or without a process."""
    return {"result": "fail", "checks": [], "cost_usd": 0.0, "note": note}


def _step_start_event(job, pid, pid_start):
    """The step_start event of a job."""
    return {"type": "step_start", "unit": job["unit"], "step": job["step"],
            "station": job["station"], "run": job["run"], "attempt": job["attempt"],
            "pid": pid, "pid_start": pid_start}


def _nearest_agent(route, step, stations):
    """Index of the nearest earlier agent station, else 0."""
    for index in range(step - 1, -1, -1):
        if stations.get(route[index], {}).get("kind") == "agent":
            return index
    return 0


def _goto(job, cfg, result):
    """Where a unit goes after a step ends, by the contract rules."""
    step, route = job["step"], job["route"]
    if result == "pass":
        return step + 1
    if result == "lost":
        return step
    if job["attempt"] > cfg.get("retries", 1):
        return None
    target = cfg.get("on_fail")
    if target in route and route.index(target) < step:
        return route.index(target)
    return step


def _approve_ask(unit, station, ask_id):
    """The ask that a unit arriving at a human station opens, or re-opens as a new revision."""
    title = f"{unit.get('title') or unit['id']} at {station}"
    return {"type": "ask", "id": ask_id, "title": title[:120],
            "question": "Pass this unit on, or send it back with a note?", "kind": "approve",
            "files": [], "unit": unit["id"]}


def summary_of(text):
    """The review summary: the text after REVIEW: on the last line, else the first 200 characters."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return "no summary"
    last = lines[-1]
    if "REVIEW:" in last:
        after = last.split("REVIEW:", 1)[1].strip()
        if after:
            return after
    return text.strip()[:SUMMARY_CHARS] or "no summary"


def _review_fault(out, is_error):
    """Why a review failed, or None when it ran and reported no error."""
    if out["timed_out"]:
        return "timed out"
    if out["error"]:
        return out["error"]
    if out["rc"] != 0:
        return runner._exit_note(out)
    if is_error:
        return "agent reported an error"
    return None


class Conveyor:
    """Runs the factory line for one root."""

    def __init__(self, root):
        self.root = os.fspath(root)
        self.config = load_config(self.root)
        self.stations = self.config.get("stations") or {}
        self.git = self.config.get("git")
        self.review_cfg = self.config.get("review") or {}
        self.stop_after = self.config.get("station_stop_after", 3)
        self.jobs = {}
        self.results = queue.Queue()
        self.pending = []
        self.streak = {}
        self.review_job = None
        self.stopping = False
        self.recovered = False
        self.complained = None
        self.beat_at = None
        self.halt_lock = threading.Lock()  # guards stopping against job["proc"] registrations
        self.review_waiting = False  # a review is due but a gap (not the poll timer) holds it
        self.started_at = time.time()
        self.generation = {}  # station -> how many times the operator resumed it
        self.paused_seen = set()
        self.warned = set()  # operator messages already printed once

    # Loop

    def run(self, until_idle=False, once=False):
        """Run the line; return the exit code (2 when another conveyor holds the root)."""
        lock = self._lock()
        if lock is None:
            print("another conveyor is already running on this root", file=sys.stderr)
            return 2
        old = self._signals()
        try:
            self._loop(until_idle, once)
        finally:
            self._shutdown()
            for sig, handler in old:
                signal.signal(sig, handler)
            lock.close()
        return 0

    def _lock(self):
        """Take the root's conveyor lock; return the open file, or None when another holds it."""
        path = Path(self.root, "run", "conveyor.lock")
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, "a")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return None
        return handle

    def _signals(self):
        """Stop cleanly on SIGINT and SIGTERM; only the main thread may set handlers."""
        if threading.current_thread() is not threading.main_thread():
            return []

        def stop(signum, frame):
            self.stopping = True

        return [(sig, signal.signal(sig, stop)) for sig in (signal.SIGINT, signal.SIGTERM)]

    def _loop(self, until_idle, once):
        """Turn the line until stopped, idle (until_idle), or after one turn (once)."""
        while not self.stopping:
            self._beat()
            started = self._safe_turn()
            if once:
                self._drain()
                return
            if until_idle and self._quiet(started):
                return
            self._sleep()

    def _safe_turn(self):
        """One turn; an exception is printed and counts as activity, so the loop goes on."""
        try:
            return self._turn()
        except Exception as exc:  # one bad unit must not stop the line
            _say(f"conveyor error: {exc}")
            return 1

    def _quiet(self, started):
        """True when nothing started, ran, waited to be written, or is due for review."""
        return (not started and not self.jobs and not self.pending and self.review_job is None
                and not self.review_waiting)

    def _drain(self):
        """Wait for the steps and review that this run started, writing their ends."""
        while (self.jobs or self.pending or self.review_job) and not self.stopping:
            self._beat()
            self._collect(POLL_S)

    def _sleep(self):
        """Wait up to SLEEP_S, waking early when the ledger or a finished step moves."""
        try:
            seq = ledger.load(self.root)["seq"]
            end = time.monotonic() + SLEEP_S
            while not self.stopping and self.results.empty():
                left = end - time.monotonic()
                if left <= 0 or ledger.wait(self.root, seq, None, min(POLL_S, left)):
                    return
        except OSError as exc:
            self._warn_once(f"cannot watch the ledger, polling instead: {exc}")
            time.sleep(SLEEP_S)

    def _warn_once(self, text):
        """Print a problem the first time it happens; the loop goes on either way."""
        if text not in self.warned:
            self.warned.add(text)
            _say(text)

    def _beat(self):
        """Write run/conveyor.json every HEARTBEAT_S seconds."""
        now = time.monotonic()
        if self.beat_at is not None and now - self.beat_at < HEARTBEAT_S:
            return
        self.beat_at = now
        path = Path(self.root, "run", "conveyor.json")
        stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp.write_text(json.dumps({"pid": os.getpid(), "ts": stamp}), encoding="utf-8")
            os.replace(temp, path)  # a reader sees the old file or the new one, never half of one
        except OSError as exc:
            self._warn_once(f"cannot write the heartbeat: {exc}")

    def _shutdown(self):
        """Kill running steps and reviews, record unfinished steps as lost, remove the heartbeat."""
        with self.halt_lock:
            self.stopping = True  # from now on no process starts; see _on_start
            procs = [job["proc"] for job in list(self.jobs.values())]
        for proc in procs:
            if proc:
                runner.kill_group(*proc)
        if self.review_job is not None and self.review_job["proc"]:
            runner.kill_group(*self.review_job["proc"])
        for job in list(self.jobs.values()):
            if job["thread"] is not None:
                job["thread"].join(STOP_JOIN_S)
        if self.review_job is not None and self.review_job["thread"] is not None:
            self.review_job["thread"].join(STOP_JOIN_S)
        while True:  # results of stopped steps are not trusted: each one is recorded as lost
            try:
                self.results.get_nowait()
            except queue.Empty:
                break
        try:
            done_runs = {item["job"]["run"] for item in self.pending if "job" in item}
            lost = {"result": "lost", "checks": [], "cost_usd": 0.0, "note": "conveyor stopped"}
            self.pending += [{"job": job, "end": lost} for job in list(self.jobs.values())
                             if job["run"] not in done_runs]
            self._collect()
        except Exception as exc:
            _say(f"could not record stopped steps: {exc}")
        Path(self.root, "run", "conveyor.json").unlink(missing_ok=True)

    # One turn

    def _turn(self):
        """One pass of the line: write ends, end lost runs, pause, humans, start, review."""
        self._collect()
        if not self.recovered:
            self.recovered = self._recover()
            if not self.recovered:
                return 0
        state = self._load()
        if state is None:
            return 0
        self._line_stop(state)
        self._humans(state)
        state = self._load()
        if state is None:
            return 0
        started = self._start(state)
        if self._review(state):
            started += 1
        return started

    def _load(self):
        """The ledger state, or None (said once) when the ledger has an error."""
        state = ledger.load(self.root)
        if state["error"] is not None:
            if state["error"] != self.complained:
                _say(f"ledger error, nothing starts until it is fixed: {state['error']}")
                self.complained = state["error"]
            return None
        self.complained = None
        return state

    def _append(self, events):
        """Append events as the conveyor."""
        return ledger.append(self.root, events, by="conveyor")

    def _recover(self):
        """End every run the ledger still holds open as lost, after killing its group. True when done."""
        state = self._load()
        if state is None:
            return False
        open_runs = [run for run in state["runs"] if run["ended"] is None]
        if not open_runs:
            return True
        events = []
        for run in open_runs:
            if run["pid"] is not None and run["pid_start"] is not None:
                runner.kill_group(run["pid"], str(run["pid_start"]))
            events.append({"type": "step_end", "run": run["run"], "result": "lost", "checks": [],
                           "cost_usd": 0.0, "note": "conveyor restarted", "goto": run["step"]})
        try:
            self._append(events)
        except ledger.LedgerError as exc:
            _say(f"cannot end open runs yet: {exc}")
            return False
        _say(f"ended {len(events)} open run(s) as lost")
        return True

    # Finished steps and reviews

    def _collect(self, wait_s=0.0):
        """Write every finished step and review; the ones the ledger refuses wait for the next pass."""
        try:
            if wait_s:
                self.pending.append(self.results.get(timeout=wait_s))
            else:
                self.pending.append(self.results.get_nowait())
        except queue.Empty:
            pass
        while True:
            try:
                self.pending.append(self.results.get_nowait())
            except queue.Empty:
                break
        retry = []
        for item in self.pending:
            if not self._write_item(item):
                retry.append(item)
        self.pending = retry

    def _write_item(self, item):
        """Write one finished step or review; False when the ledger refuses for now."""
        try:
            if "review" in item:
                return self._write_review(item["review"])
            return self._write_end(item["job"], item["end"])
        except (ledger.LedgerError, OSError):
            return False

    def _write_end(self, job, end):
        """Commit and check must_change, then write the step end (and its start if none was written)."""
        cfg = self.stations.get(job["station"], {})
        if end["result"] == "pass" and job["commit"]:
            end = self._commit(job, end)
        end = runner.fit_end(dict(end, cost_usd=float(end["cost_usd"])))
        record = {"type": "step_end", "run": job["run"], "result": end["result"],
                  "checks": end["checks"], "cost_usd": end["cost_usd"],
                  "note": end["note"], "goto": _goto(job, cfg, end["result"])}
        events = [] if job["started"] else [_step_start_event(job, os.getpid(), None)]
        try:
            self._append(events + [record])
        except ledger.BrokenLedger:
            raise
        except ledger.LedgerError as exc:
            return self._refused_end(job, cfg, exc)
        self._finish(job, end)
        return True

    def _refused_end(self, job, cfg, exc):
        """The ledger refused a step end that is not a broken file: say so, then end the step as failed."""
        _say(f"{job['unit']} at {job['station']}: ledger refused the step end: {exc}")
        if not job["started"]:
            self.jobs.pop(job["run"], None)  # no run was recorded, so nothing holds the slot
            return True
        note = f"ledger refused the step end: {exc}"
        end = runner.fit_end({"result": "fail", "checks": [], "cost_usd": 0.0, "note": note})
        record = {"type": "step_end", "run": job["run"], "result": "fail", "checks": [],
                  "cost_usd": 0.0, "note": end["note"], "goto": _goto(job, cfg, "fail")}
        try:
            self._append([record])
        except ledger.BrokenLedger:
            raise
        except ledger.LedgerError as again:
            _say(f"{job['unit']} at {job['station']}: cannot end the step yet: {again}")
            return False
        self._finish(job, end)
        return True

    def _finish(self, job, end):
        """Free the job's slot and count a failure toward the line stop, unless its station was resumed since it started."""
        self.jobs.pop(job["run"], None)
        if end["result"] == "pass":
            self.streak.pop(job["station"], None)
        elif end["result"] == "fail" and job["gen"] == self.generation.get(job["station"], 0):
            self.streak.setdefault(job["station"], set()).add(job["unit"])
        _say(f"end {job['unit']} at {job['station']}: {end['result']}"
             + (f" ({end['note']})" if end["note"] else ""))

    def _commit(self, job, end):
        """Commit the agent's work and check must_change; a git error or no change fails the step."""
        unit = job["unit"]
        cfg = self.stations.get(job["station"], {})
        try:
            dirty = gitwork.changed(self.root, unit)
            if cfg.get("must_change") and not (dirty or self._has_work(unit)):
                return dict(end, result="fail", note="no change against the integration branch")
            gitwork.commit_all(self.root, unit, f"{unit}: {job['title']}")
        except (gitwork.GitError, ValueError) as exc:
            return dict(end, result="fail", note=str(exc))
        return end

    def _has_work(self, unit):
        """True when the unit branch differs in content from the integration branch since their merge base.

        A merge of the integration branch adds a commit but no content, so it does not count.
        """
        integration = self.git["integration"]
        result = subprocess.run(
            ["git", "-C", self.root, "diff", "--quiet",
             f"refs/heads/{integration}...refs/heads/unit/{unit}"],
            capture_output=True, text=True)
        return result.returncode == 1

    def _write_review(self, data):
        """Write the review event and remember where the ledger stood after it."""
        job = data["job"]
        self._append([{"type": "review", "seq_seen": job["seq_seen"],
                       "summary": data["summary"], "cost_usd": data["cost"], "ok": data["ok"]}])
        self.review_job = None
        _say(f"review: {data['summary']}")
        return True

    # Line stop and humans

    def _line_stop(self, state):
        """Pause a station after station_stop_after different units failed in a row there."""
        paused = {sid for sid, spec in state["stations"].items() if (spec or {}).get("paused")}
        for station in self.paused_seen - paused:  # resumed: steps started before now stop counting
            self.generation[station] = self.generation.get(station, 0) + 1
            self.streak.pop(station, None)
        self.paused_seen = paused
        for station, units in list(self.streak.items()):
            if len(units) < self.stop_after:
                continue
            if (state["stations"].get(station) or {}).get("paused"):
                continue
            reason = f"{len(units)} units failed in a row: {', '.join(sorted(units))}"
            self._append([{"type": "station", "id": station, "paused": True, "reason": reason}])
            self.streak.pop(station, None)
            _say(f"paused {station}: {reason}")

    def _humans(self, state):
        """Open an ask for each unit that arrived at a human station; pass the answered ones."""
        asks = {ask["id"]: ask for ask in state["asks"]}
        for unit in state["units"]:
            if unit["state"] not in ("ready", "needs_human") or unit["step"] >= len(unit["route"]):
                continue
            station = unit["route"][unit["step"]]
            if self.stations.get(station, {}).get("kind") != "human":
                continue
            ask_id = (unit["id"] + "-" + station)[:64]
            ask = asks.get(ask_id)
            try:
                if ask is None or ask.get("unit") != unit["id"] or ask["state"] == "closed":
                    self._append([_approve_ask(unit, station, ask_id)])
                elif ask["state"] == "answered" and unit["state"] == "ready":
                    self._pass_human(unit, station, ask, state["decisions"])
            except ledger.LedgerError as exc:
                _say(f"{unit['id']} at {station}: {exc}")

    def _pass_human(self, unit, station, ask, decisions):
        """Write the one batch that passes a unit (yes) or sends it back (change)."""
        note = next((d["note"] for d in decisions
                     if d["ask"] == ask["id"] and d["rev"] == ask["rev"]), "")
        step, route = unit["step"], unit["route"]
        run = _new_run()
        if ask["answer"] == "yes":
            result, goto = "pass", step + 1
        else:
            result, goto = "fail", _nearest_agent(route, step, self.stations)
        job = {"unit": unit["id"], "station": station, "step": step, "attempt": 1, "run": run}
        self._append([
            _step_start_event(job, None, None),
            {"type": "step_end", "run": run, "result": result, "checks": [], "cost_usd": 0.0,
             "note": note, "goto": goto},
            {"type": "ask_close", "ask": ask["id"], "outcome": ask["answer"]},
        ])
        _say(f"{unit['id']} at {station}: {ask['answer']}")

    # Starting steps

    def _start(self, state):
        """Start the steps the scheduler picks, skipping units already in a worker; return the count."""
        reserved = {job["unit"] for job in self.jobs.values()}
        view = dict(state, units=[dict(u, state="working") if u["id"] in reserved else u
                                  for u in state["units"]])
        picks = schedule.pick(view, self.config, time.time())
        by_id = {u["id"]: u for u in state["units"]}
        for pick in picks:
            self._start_step(by_id[pick["unit"]], pick["step"], pick["station"])
        return len(picks)

    def _start_step(self, unit, step, station):
        """Prepare one step, then start it in a worker; a failed preparation becomes a failed step."""
        cfg = self.stations[station]
        job = {"run": _new_run(), "unit": unit["id"], "title": unit.get("title") or "",
               "route": list(unit["route"]), "step": step, "station": station,
               "attempt": unit["attempt"], "started": False, "proc": None, "commit": False,
               "thread": None, "gen": self.generation.get(station, 0)}
        self.jobs[job["run"]] = job
        try:
            if cfg.get("builtin") == "merge":
                self._launch(job, self._work_merge, cfg)
            else:
                cwd = self._prepare(job, cfg)
                self._launch(job, self._work_step, unit, cwd)
        except Exception as exc:  # the step fails; the line goes on
            self.pending.append({"job": job, "end": _fail_end(str(exc))})

    def _prepare(self, job, cfg):
        """Make the unit's worktree, and refresh it before an agent step; None when git is off.

        A step is committed when its station's "commit" is true; the default is true for agents.
        """
        if not self.git:
            return None
        kind = cfg.get("kind", "script")
        job["commit"] = cfg.get("commit", kind == "agent")
        unit = job["unit"]
        path = gitwork.ensure(self.root, unit)
        if kind == "agent" and not gitwork.changed(self.root, unit):
            note = gitwork.refresh(self.root, unit)
            if note:
                _say(f"{unit}: {note}")
        return path

    def _launch(self, job, target, *args):
        """Start the worker thread of a job."""
        thread = threading.Thread(target=target, args=(job, *args), daemon=True)
        job["thread"] = thread
        thread.start()
        _say(f"start {job['unit']} at {job['station']}")

    # Workers

    def _work_step(self, job, unit, cwd):
        """Worker: run the station's command and checks, then hand the end back."""
        def progress(done, total, note):
            self._progress(job, done, total, note)

        def started(pid, pid_start):
            self._on_start(job, pid, pid_start)

        try:
            end = runner.run_step(self.root, self.config, unit, job["station"], job["run"],
                                  progress, worktree=cwd, on_start=started,
                                  halt=self._is_stopping)
        except Exception as exc:
            end = _fail_end(f"step raised: {exc}")
        self.results.put({"job": job, "end": end})

    def _work_merge(self, job, cfg):
        """Worker: merge the unit into the integration branch and run the checks there."""
        log = os.path.join(self.root, "run", "logs", f"{job['run']}.log")

        def started(pid, pid_start):
            self._on_start(job, pid, pid_start)

        def checks(items, cwd):
            # the deadline starts with the checks, not with the wait for the merge lock
            deadline = time.monotonic() + cfg.get("timeout_s", STEP_TIMEOUT_S)
            return runner.run_checks(items, cwd, self.root, job["unit"], log,
                                     deadline=deadline, on_start=started, halt=self._is_stopping)

        try:
            result = gitwork.merge(self.root, job["unit"], cfg.get("checks") or [], checks)
            end = {"result": "pass" if result["ok"] else "fail", "checks": result["checks"],
                   "cost_usd": 0.0, "note": result["note"]}
            if runner.stopped_checks(result["checks"]):
                end = dict(end, result="lost", note=runner.STOPPED_NOTE)
        except Exception as exc:
            end = _fail_end(str(exc))
        self.results.put({"job": job, "end": end})

    def _on_start(self, job, pid, pid_start):
        """Record a step's first process, and keep the newest process (a check or the command) for shutdown.

        A refused record kills the process. pid_start is the /proc text of the process;
        the ledger keeps it as an integer.
        """
        if not job["started"]:
            try:
                stored = None if pid_start is None else int(pid_start)
                self._append([_step_start_event(job, pid, stored)])
            except (ledger.LedgerError, OSError) as exc:
                _say(f"{job['unit']}: cannot record start: {exc}")
                runner.kill_group(pid, pid_start)
                return
            job["started"] = True
        with self.halt_lock:
            job["proc"] = (pid, pid_start)
            stopping = self.stopping
        if stopping:  # the shutdown may have missed this process: it is killed at once
            runner._signal_group(pid, signal.SIGKILL)

    def _is_stopping(self):
        """The halt predicate of the runner: True once the conveyor is stopping."""
        return self.stopping

    def _progress(self, job, done, total, note):
        """Record a progress report of a running step; a refused one is ignored."""
        try:
            self._append([{"type": "progress", "run": job["run"], "done": done,
                           "total": total, "note": note}])
        except (ledger.LedgerError, OSError):
            pass

    # Review

    def _review(self, state):
        """Start the orchestrator review when one is due; True when it started.

        Everything comes from the ledger, so a restart changes nothing. Let S be the seq_seen
        of the last review event that is ok (0 without one). Event triggers have a seq above S:
        a stop, an answer, a station pause, or an idle line with units left. Timer triggers need
        no new event: open loops that nobody handles, or events after the last review, once the
        poll wait has passed. After a failed review the wait is 60 s, doubled for each trailing
        failure, and never more than max_every_s.
        """
        cfg = self.review_cfg
        self.review_waiting = False
        if self.review_job is not None or not cfg.get("command"):
            return False
        day_usd = (self.config.get("budget") or {}).get("day_usd")
        if day_usd is not None and state["cost_today"] >= day_usd:
            return False
        last = state["reviews"][-1] if state["reviews"] else None
        kind = self._review_due(state, last, cfg)
        if kind is None:
            return False
        failures = attention.review_failures(state)
        if last is not None or kind == "timer":
            since = _epoch(last["ts"]) if last is not None else self.started_at
            if time.time() - since < self._gap(state, kind, cfg):
                # Held back. A poll wait alone is not waiting, and neither is a line that failed 3 times.
                self.review_waiting = failures < FAILURE_LIMIT and not (kind == "timer" and failures == 0)
                return False
        job = {"seq_seen": state["seq"], "proc": None, "thread": None}
        self.review_job = job
        thread = threading.Thread(target=self._work_review, args=(job, cfg["command"]), daemon=True)
        job["thread"] = thread
        thread.start()
        _say("start review")
        return True

    def _gap(self, state, kind, cfg):
        """Seconds to wait after the last review before the next one may start.

        A failed last review and a timer trigger wait attention.next_poll_s, the same wait the
        page shows as "next in". An event after a good review waits REVIEW_GAP_S.
        """
        if kind == "timer" or attention.review_failures(state):
            every_s = cfg.get("every_s", DEFAULT_EVERY_S)
            max_every_s = cfg.get("max_every_s", DEFAULT_MAX_EVERY_S)
            return attention.next_poll_s(state, every_s, max_every_s)
        return REVIEW_GAP_S

    def _review_due(self, state, last, cfg):
        """The trigger that makes a review due: "event", "timer" or None.

        "event": a stop, an answer or a station pause with a seq above S, or an idle line (no
        unit ready or working while units are left) with events after the last review.
        "timer": open loops, or any events after the last review; the poll wait decides when.
        An ask at a human station never counts. last is the last review event (or None).
        """
        ok = [review for review in state["reviews"] if review.get("ok", True) is not False]
        seen = ok[-1]["seq_seen"] if ok else 0
        stopped = {unit["id"] for unit in state["units"] if unit["state"] == "stopped"}
        if any((unit["stopped_seq"] or 0) > seen for unit in state["units"]
               if unit["state"] == "stopped"):
            return "event"
        human = [st for st, spec in self.stations.items() if (spec or {}).get("kind") == "human"]
        for ask in state["asks"]:
            if ask["state"] != "answered" or (ask["answer_seq"] or 0) <= seen:
                continue
            at_human = ask["unit"] is not None and any(
                ask["id"] == (ask["unit"] + "-" + st)[:64] for st in human)
            if not at_human and (ask["kind"] == "text" or ask["unit"] in stopped):
                return "event"
        paused = {sid for sid, spec in (state.get("stations") or {}).items()
                  if (spec or {}).get("paused")}
        if paused and any(event.get("by") == "conveyor" and event.get("paused")
                          and event.get("id") in paused
                          for event in ledger.wait(self.root, seen, ["station"], 0)):
            return "event"
        after = last["seq"] if last is not None else 0
        if state["seq"] > after:  # the weaker triggers need events after the last review
            left = [unit for unit in state["units"] if unit["state"] not in ("done", "dropped")]
            active = any(unit["state"] in ("ready", "working") for unit in state["units"])
            if left and not active:
                return "event"
            return "timer"
        if attention.open_loops(state):
            return "timer"
        return None

    def _work_review(self, job, command):
        """Worker: run the review command with the orchestrator brief on stdin.

        A review fails when the command cannot start, times out, exits non-zero or its JSON
        says is_error. A failed review keeps its cost and its summary starts with "review failed: ".
        """
        lines = []

        def on_line(stream, line):
            if stream == "stdout":
                lines.append(line)

        def on_start(pid):
            job["proc"] = (pid, runner._proc_start(pid))

        summary, cost, ok = "no summary", 0.0, False
        try:
            brief = Path(self.root, "agents", "orchestrator.md")
            text_in = brief.read_text(encoding="utf-8") if brief.is_file() else ""
            env = dict(os.environ, FACTORY_ROOT=self.root, FACTORY_ACTOR="orchestrator")
            log = os.path.join(self.root, "run", "logs", f"review-{int(time.time() * 1000)}.log")
            argv = runner._subst(list(command), {"root": self.root, "worktree": self.root})
            out = runner._run_process(argv, self.root, env, time.monotonic() + REVIEW_TIMEOUT_S,
                                      log, "review", on_line, on_start, text_in)
            cost, text, is_error = runner._agent_output(lines)
            fault = _review_fault(out, is_error)
            if fault is None:
                ok = True
                summary = summary_of(text if text is not None else "\n".join(lines))
            else:
                summary = f"review failed: {fault}"
        except Exception as exc:
            summary = f"review failed: {exc}"
        self.results.put({"review": {"job": job, "summary": summary[:SUMMARY_CHARS], "cost": cost, "ok": ok}})
