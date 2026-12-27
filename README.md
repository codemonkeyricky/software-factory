# Software factory

A small line that turns goals and units of work into finished, tested changes. Units move from station to station (build, verify, merge). Agents do the building; scripts run the checks; a person approves where you say so. A local dashboard shows what is moving, what is stuck and what needs an answer.

Standard library only, Python 3.12 or later. The agents use the `claude` program.

## Try the demo

```
bin/factory demo
```

This copies `examples/demo` to a new temporary folder, adds 12 units of pretend car work, runs the line and the dashboard together, and prints the address. Press Ctrl-C to stop. The dashboard port is 8990 unless `factory.json` sets `"port"`; `bin/factory demo --port N` picks another one. The demo uses no tokens: its stations run `examples/demo/step.py`, which sleeps and prints progress. One unit always fails and stops. One unit waits for your approval on the dashboard.

## Start a real project

```
bin/factory init ~/work/my-line        # writes factory.json, agents/, the ledger folder, bin/factory
# edit ~/work/my-line/factory.json: name, git base, station commands
bin/factory --root ~/work/my-line add goals-and-units.json
bin/factory --root ~/work/my-line up   # line and dashboard together, until Ctrl-C
bin/factory --root ~/work/my-line check
```

`init` writes `factory.json`, a copy of `agents/`, the `ledger/` folder with an empty ledger, the `.gitignore` lines, and `bin/factory`. It refuses to run when `factory.json` or `bin/factory` already exists, and writes nothing in that case.

`bin/factory` in a project is a small launcher. It runs the `bin/factory` of the install that made the project, with the project as the factory root. The install path is written into the launcher at `init`. Set `FACTORY_HOME` to a different install folder to use that one instead. If the install is gone, the launcher prints one line that names the missing folder and exits 1. Its `FACTORY_ROOT` default is the project; `--root` still wins.

The orchestrator adds and asks with one-line forms, so its permission can stay `bin/factory:*`: `bin/factory add goal --id ID --title T [--priority N]`, `bin/factory add unit --id ID --goal G --title T --brief B [--route a,b,c] [--need unit:x] [--priority N]`, and `bin/factory ask --id ID --title T --question Q --kind approve|choice|text [--option id=label] [--recommend id] [--unit ID] [--file PATH]`. The file forms `add FILE.json` / `add -` and `ask FILE.json` / `ask -` still work.

`--root` may be left out when you are inside the folder that holds `factory.json`. `up` refuses to start when `check` finds a problem. `check` also reports a missing `bin/factory` when `review` is set, because the orchestrator runs through it. A project made before `bin/factory` existed needs a copy of one from a new `init`.

`FACTORY_ACTOR` sets who writes the events of a command. The orchestrator's review sets it to `orchestrator`; unset means `cli`; any other value is an error. The orchestrator may retry a unit only `review.max_rescues` times (2 by default) without a person's retry in between. After that its retry is refused with `rescue limit reached: ask the user`. A retry by a person resets the count.

Port 8990 may be taken. Either start with `bin/factory --root ~/work/my-line up --port N`, or set `"port"` in `factory.json` once. The address is printed when the dashboard starts.

Keep the factory root out of `~/.claude`. Agents may not edit files there, so every unit that needs an edit fails.

## A station that is a script and writes files

A script station does not commit what it writes. Its files stay uncommitted in the unit's worktree, and the merge leaves them out, with a note that names them. To keep them, set `"commit": true` on that station, so a passed step is committed as an agent's work is. `check` refuses `commit` on a human station and when `git` is null.

## How work flows

```
goal and units (ledger) -> build -> verify -> merge -> factory/integration
                             ^         |
                             +---------+  a failed check goes back to build
                 approve (a person, only where a unit's route has it)
```

- A unit is `ready` when its `needs` are done. The conveyor starts it at its next station when that station has room.
- `build` is an agent in its own git worktree on branch `unit/<id>`. It must change something.
- `verify` runs the checks, for example `python3 -m pytest -q`. A failure sends the unit back to `build` with the failed check in `last_fail`.
- `merge` merges the unit branch into `factory/integration` with `--no-ff`, runs the checks there, and undoes the merge if they fail.
- Every step writes its result to the ledger. Nothing is kept only in memory.

## How the line keeps moving

- The script polls the ledger every second. That check costs no tokens.
- A model review starts on a stop or an answer. It also starts on a timer while open loops exist (work nobody is handling): every 20 minutes (`review.every_s`), doubling to 4 hours (`review.max_every_s`) while a review changes nothing.
- A quiet factory costs nothing: with no open loops and no new events, no review runs.
- `bin/factory up` must stay running. It runs the line and the dashboard; if it stops, nothing moves.

## The Toyota ideas and where they live

| Idea | What it does here | Where |
| --- | --- | --- |
| Pull | A station takes a unit only when it has room and the unit is ready. Units nearest the end go first. | `factory/schedule.py` |
| WIP limits | Each station has a `wip` count; work above it waits. | `factory.json` stations, `schedule.py` |
| Jidoka | A failed check stops the step, sends the unit back with the reason, and stops the unit after its retries. | `factory/runner.py`, `factory/conveyor.py` |
| Line stop | When `station_stop_after` units fail in a row at one station, that station pauses until you resume it. | `factory/conveyor.py` (`_line_stop`) |
| Andon | Stopped units, paused stations and open asks show at the top of the dashboard and in `status`. | `factory/server.py`, `web/index.html` |
| Poka-yoke | Every event is checked against the schema before it is written. The CLI refuses answer events. | `factory/event.schema.json`, `factory/ledger.py`, `factory/cli.py` |
| Genchi genbutsu | Every run keeps its log, and each failed check its last lines. | `run/logs/`, `factory/runner.py` |
| Kaizen | `bin/factory kaizen` prints the bottleneck, first-pass rates, top failures and cost. | `factory/metrics.py` |

## Answers

A question is an ask in the ledger. The conveyor opens one when a unit reaches a human station, and the orchestrator opens others when a unit needs a decision. Open asks show on the dashboard at `http://127.0.0.1:8990/`. Answer there:

- `yes` passes an approval. `change` needs a note and sends the unit back to the nearest earlier agent station with that note.
- A choice takes one option id. A text ask takes a note.
- Units that do not need the ask keep going. Only units listed in its `needs`, or waiting at its station, stop.
- You can change an answer until the ask is closed. The CLI never answers.
- The code guards existing units: a fixed route cannot change and a retry cannot skip a human station. For new units, keeping the human stations of the old route is a rule in the orchestrator prompt, not enforced.

## States

- `ready`: can start at its next station when there is room.
- `working`: a step is running.
- `blocked`: a unit it needs is not done.
- `needs_human`: it waits for an answer, or sits at a human station.
- `stopped`: its retries are used up. `status` shows its last failure and the run id.
- `done`, `dropped`: finished, or dropped with `bin/factory drop`.

## Costs and limits

- Agents start with `--setting-sources project`, so your own global rules and hooks do not apply to them. They also use `--strict-mcp-config` and a fixed `--allowedTools` list.
- Each agent call has `--max-budget-usd 1` in its station's `command`. That flag enforces the per-run budget, `budget.run_usd`: the conveyor never reads `run_usd`, it only shows it. `day_usd` (10 in the template) stops agent stations for the rest of the UTC day once the day's cost reaches it.
- `timeout_s` (1800 by default) ends a step. `retries` (1 by default) says how often a station may fail before the unit stops.
- The factory merges only into `factory/integration`. It refuses `main`, `master` and the base branch, and it never pushes.

## What it does not do

- It does not push, open pull requests or deploy anything.
- It does not pick its own work. Units come from you, or from the orchestrator prompt in `agents/orchestrator.md`.
- It is not safe against a hostile local user: the ledger is an ordinary file, and the dashboard only checks the local host and origin.
- It does not enforce `run_usd` per run; the per-call flag does that.

## Tests

```
python3 -m pytest -q
```

About 20 seconds. `tests/test_e2e.py` runs the demo, posts an answer over HTTP and checks that the unit starts within 5 seconds. The other test files use temporary folders and make no network calls and no model calls.

## Layout

- `bin/factory`: the command line.
- `factory/`: ledger, schedule, runner, gitwork, conveyor, metrics, server, cli.
- `agents/`: prompts for the builder, the reviewer and the orchestrator.
- `examples/demo/`: the demo line.
- `web/index.html`: the dashboard page.
- `docs/contract.md`: the contract every module follows. Read it before changing anything.
