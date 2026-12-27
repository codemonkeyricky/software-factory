# Factory contract

Every module follows this file exactly. Change it here first, then in the code.

**Files under `--root`:** `factory.json` (config), `ledger/ledger.jsonl` (append only, kept in git), `ledger/files/<ask>/` (previews), `run/` (ignored: locks, logs, worktrees).

**factory.json:** `{"name","port":8990,"stations":{<id>:{"kind":"script"|"agent"|"human","command":[argv],"prompt":"agents/x.md","checks":[{"name","command":[argv]}],"wip":int,"timeout_s":int,"retries":int,"on_fail":station|null,"commit":bool}},"default_route":[ids],"budget":{"run_usd":1,"day_usd":10},"review":{"every_s":1200,"max_every_s":14400,"command":[argv],"max_rescues":2},"station_stop_after":3}`. In argv, `{unit}`, `{root}`, `{worktree}` and `{prompt_file}` are replaced as whole strings; no shell.

**Event:** `{"v":1,"seq":line number from 1,"ts":ISO UTC,"by":"user"|"conveyor"|"orchestrator"|"cli","type",...}`. Only the server writes `by:user`. Ids match `^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$`.

| type | fields |
| --- | --- |
| `goal` | id, title, priority (lower first) |
| `unit` | id, goal, title, brief, route, needs `["unit:x","ask:y"]`, priority, params. Same id updates the given fields; route is fixed once the unit is started, retried, asked about, or has a human station, and a different route is then refused |
| `unit_drop` | id, note |
| `unit_retry` | id, note, from_step or null. Resets attempts; counts as one rescue when by orchestrator |
| `step_start` | unit, step (index), station, run (unique id), attempt, pid, pid_start |
| `progress` | run, done, total, note |
| `step_end` | run, result `pass`/`fail`/`lost`, checks `[{name,ok,exit,seconds,tail}]`, cost_usd, note (max 20000 characters; check names 300; tails 2000, see `runner.fit_end`) |
| `station` | id, paused, reason |
| `ask` | id, title, question, kind `approve`/`choice`/`text`, options `[{id,label}]`, recommend, files, unit or null. Same id again is a new revision |
| `answer` | ask, rev, answer (`yes`, `change`, an option id, or `text`), note. Last one on the current revision wins. An answer by user to an ask whose `unit` is stopped sets that unit's `rescues` to 0 |
| `ask_close` | ask, outcome. Refused with no answer on the current revision while a unit that is not done or dropped needs it (`ask:<id>` in needs, or its `unit`) |
| `review` | seq_seen, summary, cost_usd, ok (boolean, optional; absent means true). `step_start`, `progress`, `step_end` and `review` are written only by `by: conveyor`; any other writer is refused |

**Derived unit state, first match wins:** done, dropped, working, stopped (attempts used up), needs_human (an unanswered ask in needs, or at a human station), blocked (a needed unit is not done), ready.

**Rules:**
- An ask counts as answered once it has an answer on the current revision; no agent is needed to unblock its units.
- `lost` does not use up an attempt.
- At a human station the conveyor writes the ask. `yes` passes the step; `change` needs a note and sends the unit back to the nearest earlier agent station with that note.
- An invalid line is reported in `error`, and writers refuse to append until it is fixed. Batches are all or nothing. Appends use flock plus fsync.
- On append only, an `ask` event by `orchestrator` with the id of an ask that is answered, not closed and not stale is refused: `ask ID is answered: act on the answer, then close it`. Replay does not apply this rule, so a ledger that already holds such an event still loads. Other writers are not changed.
- `bin/factory status` lists, before the station lines, one `answered ASK for UNIT: LABEL (NOTE)` line for each answered ask that is not closed and is a text ask or names a stopped unit. LABEL is the option label for choice, `yes` or `change` for approve, and the note for text (then no parenthesis). The parenthesis is left out when the note is empty, and `for UNIT` when the ask has no unit. Closed asks are not listed. These lines are cut last when the status is too long. A `stopped` line ends with `last line` set to the last line of the check's tail, or, with no failed check, the last line of `last_fail.note`.

**`ledger.load(root)` returns:** `{"seq","error","goals":[],"units":[{...fields,"state","step","steps","attempt","rescues","progress":0..1,"run","waiting_on":[],"last_fail"}],"stations":{},"asks":[{...,"rev","state":"open"|"answered"|"closed","answer","answer_seq"}],"decisions":[newest first],"runs":[],"reviews":[{...,"ok"}],"cost_today"}`. Unit progress = (finished steps + reported part of the current step) / steps.

**Python interfaces:**
- `ledger.load(root)`, `ledger.append(root, events, by)`, `ledger.wait(root, after_seq, types, timeout)`
- `schedule.pick(state, config, now) -> [{"unit","step","station"}]` (pure)
- `runner.run_step(root, config, unit, station, run, on_progress) -> step_end fields`. Workers report by printing `FACTORY-PROGRESS done/total note`. For agent stations it also writes the prompt file and reads cost from the JSON output.
- `gitwork.ensure(root, unit) -> path`, `gitwork.merge(root, unit, checks) -> {"ok","note","checks"}`, `gitwork.remove(root, unit)`
- `attention.open_loops(state) -> [{"kind","id","text"}]` (pure): work nobody handles and that does not wait on the user. Kinds in order: `answered` (id = ask id; a text ask, or an ask whose unit is stopped), `stopped` (id = unit id; no open or answered ask names it), `paused` (id = station id; paused by the conveyor), `dead-need` (id = unit id; it needs a dropped unit), `review-failed` (id = `review`; the last review is not ok). `text` is one sentence under 160 characters. The `stopped` and `dead-need` texts name the unit by its title in quotes (not its id), and the stop reason starts in lower case, for example `"Glue the frame" is stopped: attempts used up`.
- `attention.next_poll_s(state, every_s, max_every_s) -> number`: seconds to wait after the last review before polling again, never under 60. After n trailing failed reviews (`review_failures`, n at least 1) it is `max(60, min(max_every_s, 60 * 2**n))`. Otherwise it starts at every_s and doubles for each trailing review that changed nothing (its seq is its seq_seen + 1, and its seq_seen is the seq of the review before it), never above max_every_s.
- `attention.review_failures(state) -> int`: the number of trailing reviews with ok false.
- `metrics.compute(state, config, now) -> {"left","done","total","eta","eta_reason","stations":{id:{"wip","busy","queue","cycle_s","first_pass"}},"bottleneck","top_failures":[],"done_by_hour":[]}` (pure)

**HTTP:** `GET /` page. `GET /api/state` returns `{"state","metrics","config","can_answer","conveyor_alive","attention":{"loops":[...],"next_poll_s":number or null}}`, where `loops` is `open_loops(state)` and `next_poll_s` is the wait after the last review (null when no review is configured). `GET /files/<ask>/<name>` serves only files an ask names. `POST /api/answer {"ask","rev","answer","note"}` returns 200, or 400 `{"error"}`. Host and Origin are checked; body limit 16 kB.

**CLI:** `init PATH`, `run [--once|--until-idle]`, `serve`, `status [--json]`, `next`, `add FILE.json` or `add -` or the one-line `add goal|unit` forms, `retry`, `drop`, `ask FILE.json` or `ask -` or the one-line `ask` form, `close`, `pause`, `resume`, `wait`, `check`, `kaizen`. It refuses `answer` events.

## Details

These settle anything the parts above leave open. Where they differ, this section wins.

**Config**
- Top-level `"git": {"base":"main","integration":"factory/integration"}` or `null`. With `null` there are no worktrees: `{worktree}` is `{root}`, and nothing is committed or merged.
- A station may have `"builtin":"merge"` instead of `command` (kind `script`). The conveyor then calls `gitwork.merge` with that station's `checks`.
- A station may have `"commit": true|false`. The default is true for an agent and false for a script. It needs git: `check` refuses it on a human station or when `git` is null. With true, a passed step is committed (`gitwork.commit_all`) as an agent step is. With false, a script's files stay uncommitted in the unit worktree.
- An agent station may have `"must_change": true`: the step fails unless the unit has uncommitted changes or a non-empty `git diff integration...unit/<id>`. A merge of the integration branch adds a commit with no content, so it does not count.
- Placeholders are replaced inside each argv item. There is never a shell. Commands and checks run with cwd = the worktree. `command` may be empty for a station that only has checks.
- Defaults when missing: wip 1, timeout_s 1800, retries 1, on_fail null, checks [].
- `day_usd` counts the current UTC day.

**What the conveyor decides, it records**
- `step_end` also carries `goto`: a step index or null. `pass`: step + 1 (equal to the route length means done). `lost`: the same step. `fail`: the index of `on_fail` if set and earlier in the route, else the same step; null when attempts are used up, which means the unit is `stopped`. Replay only follows `goto`; it never works out retries from the config.
- attempt = 1 + the number of `fail` ends of that step since the unit's last `unit_retry`. Attempts are used up when the fails of that step since then exceed `retries`.
- `unit_retry` moves the unit to `from_step`, or to the step where it stopped when null, and clears `stopped`. `rescues` counts the `unit_retry` events by `orchestrator` since the last one by `cli` or `user`.
- `from_step` of a retry must be an integer from 0 to the unit's current step, for `by: orchestrator` and `by: cli` alike. A larger one is refused with `retry from step N is past step M of UNIT`.
- Only one run per unit is open at a time. `ledger.append` refuses a `step_start` for a unit that is not `ready` (exception: the human step batch below), a second end for a run, and `progress` or `step_end` for a run that is not open.

**Human stations**
- `ledger.load` reads station kinds from `factory.json`; if that file is missing, every station counts as `script`.
- When a unit reaches a human station and has no ask that is open or answered, the conveyor appends an ask of kind `approve`, id `<unit>-<station>` cut to 64 characters, with `unit` set. The unit is `needs_human` from the moment it arrives there.
- Once answered, the conveyor appends one batch: `step_start` (pid null, attempt 1), `step_end`, `ask_close`. `yes` is `pass`. `change` is `fail` with `goto` = the nearest earlier agent station (else step 0) and the user's note. A `change` never uses up attempts.
- An answer can be changed until the ask is closed. `change` and `text` need a note.
- A human-station ask with `unit` set is stale when the unit arrived again, after the ask's revision seq, at a step at or before its human station. Arrivals are the unit's creation (step 0), each `unit_retry` (at its `from_step`) and each `step_end` with a goto (at that goto). The station is the highest route index of a human station whose ask id is the ask's, so a route that visits the same human station twice needs a new answer on the second visit. Moving past the station does not make the ask stale, nor does a retry of a later step; a fail or retry that sends the unit back to the station or earlier does. A stale ask is `closed` in the view and refuses answers; the unit must be asked again.
- An ask in `needs` does not have to be closed: answered is enough. A closed ask also counts as answered, unless it is stale. A stale ask, answered or closed, never counts as answered; the unit must be asked again. So a unit that needs another unit's human-station ask may run once that ask is approved, and still after that unit has moved on past the station or is done.

**State fields**
- Each unit also has `goto_note` (the latest unit_retry note or change note since the last pass, or null), `stopped_reason`, `created_seq`, and `started_at`, `finished_at` (ISO or null). `last_fail` is `{"station","note","checks":[failed checks only]}` or null.
- `progress` is 1 when done. The reported part is done/total of the open run, clamped to 0..1.
- `runs`: `[{"run","unit","step","station","attempt","started","ended"|null,"result"|null,"cost_usd","pid","pid_start","checks","note","done","total"}]`, oldest first.
- `goals`: `[{"id","title","priority","units","units_done"}]`; dropped units are not counted.
- `stations`: `{<id>: {"paused":bool,"reason":text|null}}`, only for stations named by events.
- `error` is null or text. A missing ledger is an empty state with error null. Unknown fields in events are refused.
- `cost_today` adds the `cost_usd` of `step_end` and `review` events of the current UTC day.

**Scheduling order**
- Only `ready` units, never at human stations or paused stations, never above `wip`. When `cost_today >= day_usd`, agent stations get nothing.
- Stations nearest the end of the route are filled first. Within a station: goal priority, then the goal with the fewest running units, taking turns, then unit priority, then `created_seq`.

**Line stop**
- When `station_stop_after` different units fail in a row at one station, with no pass between them, the conveyor pauses that station with a reason. Other stations go on. Only `resume` starts it again, and the count starts from there.

**Orchestrator review**
- Let S be the `seq_seen` of the last `review` event (0 without one). A review is due when one of these has a seq above S: the stop of a unit that is still `stopped` (its `stopped_seq`); the answer (`answer_seq`) of an ask that is not `closed` and is a `text` ask or names a `unit` that is `stopped`; a station pause written by the conveyor that is still in force. An ask at a human station never counts. A review's `seq_seen` is the seq of the state its process started with, so a stop or answer that comes later starts another review, and each one starts at most one.
- S is the `seq_seen` of the last `review` event that is ok (0 without one). A failed review never moves S, so the stop or answer it did not handle is still due.
- The weaker triggers count only when the ledger holds events after the last `review` event itself: no unit ready or working while units are left (an event trigger, 60 s gap), or any such events once the poll wait has passed (a timer trigger).
- Timer trigger, no new event needed: `attention.open_loops(state)` is not empty and the poll wait has passed since the last `review` event. The poll wait is `attention.next_poll_s(state, review.every_s, review.max_every_s)`, never under 60 s; the conveyor uses the same function for the gap after a failed review, so the page's "next in" is always true. With no open loops and no new events, no review runs.
- After failures: the wait after the last review is `max(60, min(max_every_s, 60 * 2**n))` for n trailing failed reviews (`attention.next_poll_s`). It applies to every trigger, and a retry after a failed review comes after that wait even with no new events, because the `review-failed` open loop is then a timer trigger.
- Never two at once, never when the day budget is used up, and never less than 60 s after the `ts` of the last `review` event. A due review held back by a gap sets `review_waiting`, also on the first turn after a restart. A review held back only by the poll wait does not, and neither does one held back after 3 trailing failures. The last review is read from the ledger, so a restart changes nothing.
- A review's `ok` is false when its process cannot start, times out, exits non-zero, or its JSON says `is_error`. Its summary starts with `review failed: `. Its cost is still counted.
- `review.max_every_s` is the longest poll wait, default 14400. Config `check` requires it to be a whole number not less than `every_s`.
- A review that is due but still inside its gap is not idle: `run --until-idle` waits for the gap, runs the review, then decides. With no review configured or the day cap reached, it ends as before. `run --until-idle` ends after 3 trailing failed reviews, even with open loops.
- It is a child process with `FACTORY_ACTOR=orchestrator`. After `max_rescues` rescues of a unit, a retry by the orchestrator is refused and the orchestrator must ask the user.
- The user's answer is the fresh allowance: an `answer` by user to an ask whose `unit` is stopped sets that unit's `rescues` to 0, so the orchestrator may retry it again with the answer in the note. An answer to an ask for another unit does not reset it. The limit itself is unchanged.

**Agents**
- For agent stations the runner writes the prompt file to `run/prompts/<run>.md` and feeds it to the command on stdin. It holds the station prompt, then the unit's title and brief, then `last_fail` and `goto_note` if set.
- Cost is `total_cost_usd` of the JSON object the command prints. Missing or unreadable output means cost 0, and the step fails if `is_error` is true.
- The agent's final text (`result` in that JSON) is saved as `run/results/<run>.txt`. If its last non-empty line starts with `BLOCKED:` or `VERDICT: FAIL`, the step fails with that line as the note.
- Full signature: `runner.run_step(root, config, unit, station, run, on_progress, worktree=None, on_start=None, halt=None)`; `on_start(pid, pid_start)` is called for every process started, the step and each check. `halt()` is checked before each process starts; once it is true nothing new starts. Also `runner.run_checks(checks, cwd, root, unit_id, log_path, deadline=None, env=None, on_start=None, halt=None)` and `runner.kill_group(pid, pid_start)`. `run_checks` returns one result per configured check: a check that did not run, or was cut off by the deadline, has `ok` false, `exit` null and a tail of `not run: out of time` (`timed out` after its own output for the one cut off). A check that did not run because `halt()` was true has the tail `not run: conveyor stopped`. Merge checks get a deadline of the station's `timeout_s` (default 1800), counted from the start of the checks inside `run_checks`, not from the wait for the merge lock, and the conveyor's `on_start` and `halt`, so shutdown kills them.
- After an agent step passes its checks, the conveyor calls `gitwork.commit_all`. Agents do not run git.

**Git work**
- Also: `gitwork.commit_all(root, unit, message) -> sha or null`, `gitwork.changed(root, unit) -> bool` (counts uncommitted work), `gitwork.refresh(root, unit) -> note or null`.
- Unit branch `unit/<id>`, worktree `run/worktrees/<id>`, cut from the integration branch, so it holds the work of the units it needed. `ensure` creates the integration branch from `base` when it is missing. The integration branch has its own worktree, `run/worktrees/_integration`.
- `refresh` runs before every agent step: it merges the integration branch into the unit branch. On a conflict it undoes the merge, keeps the old branch as `unit/<id>-old-<n>`, starts again from the integration branch and says so in the note.
- Full signature: `gitwork.merge(root, unit, checks, run_checks)`; `run_checks(checks, cwd)` returns the check results. In `gitwork`, `unit` is the unit id.
- `merge`: record the sha, merge with `--no-ff`, run the checks there. On any failure reset that worktree hard to the recorded sha. It never touches the user's checkout, never pushes, and refuses if the integration branch is `main`, `master` or `base`.
- Uncommitted files in the unit worktree (ignored files do not count) are never merged. When nothing else is left to merge, the merge fails with the note `uncommitted files would be lost: a, b, c (+n more); set "commit": true on the station that writes them` (first three names). Otherwise the merge goes on and its note says the same after `merged unit/<id>;`. The files stay in the unit worktree either way.

**Processes**
- One conveyor per root: `run/conveyor.lock` (flock). It writes `run/conveyor.json` `{"pid","ts"}` every 5 s; `conveyor_alive` means `ts` is under 15 s old and the pid exists.
- Each step runs in its own process group. On timeout: SIGTERM, 5 s, SIGKILL. The step fails with the note `timed out`.
- Shutdown: once the conveyor is stopping, no process starts (a step, a check or a merge check). A process registered through `on_start` after that is killed at once. A step with a check that did not run because of the stop is `lost`, never `fail` and never `pass`, and the integration branch does not move.
- At start the conveyor ends every open run as `lost`, after killing its process group if pid and pid_start (field 22 of `/proc/<pid>/stat`) still match.
- `progress` events: at most one every 2 s per run, plus the last one.
- `ledger.wait` returns the matching events (`types` null means any), or `[]` at timeout. It polls the file size every 0.5 s.
- Logs of each run: `run/logs/<run>.log`. A check's `tail` is the last 2000 characters.

**Trust**
- Ledger text comes from agents. The page shows it with `textContent` only. `by:user` is refused by the CLI, but any process of the same user could write the file: this guards against mistakes, not attacks.

**Writes and failures**
- A failed batch write (for example a full disk) truncates the ledger file back to its old length under the lock, then raises. An id ending in a newline is refused.
- `runner.fit_end` cuts `note` to 20000 characters, check names to 300 and tails to 2000 before a `step_end` is written. A `step_end` the ledger still refuses is written again as a minimal `fail` end with the refusal as its note; a step that was never started writes nothing and frees its slot.
- A finished step never holds a slot.
- An OSError while writing `run/conveyor.json` or while watching the ledger is printed once, and the loop goes on.
- When a station is resumed, the conveyor starts a new generation for it. A failure of a step started in an older generation does not count toward `station_stop_after`.

**Launcher, actor, add and merge rules**
- `add` takes only `goal` and `unit` events; any other type refuses the batch.
- One-line forms (one shell argument per flag, no heredoc needed): `add goal --id ID --title T [--priority N]`; `add unit --id ID --goal G --title T --brief B [--route a,b,c] [--need unit:x ...] [--priority N]`; `ask --id ID --title T --question Q --kind approve|choice|text [--option id=label ...] [--recommend id] [--unit ID] [--file PATH ...]`. Priority defaults to 0. The same validation as the file forms applies. A flag the form does not take, a missing required flag or a bad value is one line on stderr with exit 1. `goal` and `unit` are reserved words for `add`: a file of that name is given as `./goal`.
- `init` writes a `bin/factory` launcher that runs the install this project was made with.
- `FACTORY_ACTOR=orchestrator` makes the CLI write `by: orchestrator`; a retry by the orchestrator is refused at `review.max_rescues`. Any other actor value is an error.
- Merge checks run on a detached head, and the integration branch moves only after they pass; a failed merge leaves the branch where it was.
- A merge passes only with one ok result per configured check.
- A merge fails with a clear note while `factory/integration` is checked out in any folder.
