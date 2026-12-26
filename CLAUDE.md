# CLAUDE.md: software factory

For an agent working in this repo, or coordinating a factory by hand.

## Contract first
- Read `docs/contract.md` in full before you change code. It fixes every name, shape and rule. Its Details section wins over the rest.
- Change the contract first, then the code, when a shape must change.

## The ledger
- Write the ledger only through `bin/factory` (`add`, `ask`, `retry`, `drop`, `close`, `pause`, `resume`).
- Never edit `ledger/ledger.jsonl` by hand. It is append-only and kept in git.

## Asks
- Never answer an ask. Answers come from the user on the dashboard. The CLI refuses answer events.
- Open an ask only when a unit truly depends on a decision, and give a recommendation.

## Checks
- Put a script check before any model judgement. A unit needs a check that a script can run.
- Never weaken or skip a check to make a test pass.

## Tests
- Run `python3 -m pytest -q` from the repo root. It takes about 20 seconds and needs no network, no model and no `claude` program.
- `tests/test_e2e.py` runs the demo end to end. Run it alone with `python3 -m pytest -q tests/test_e2e.py`.
- Check the template with `bin/factory check`. It must print OK.

## Scope
- Keep changes to one concern per branch, with the files it names.
- Do not commit or push to `main`. Work on a task branch and report the commit.
- Do not add a TODO, a placeholder feature or dead code.
