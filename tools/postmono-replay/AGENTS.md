# postmono-replay

The replay gate for PostMono.
[README.md](README.md) holds everything about it. This file only says where to read and which rules bind a change here.

## Where to read

- What the gate compares, and what fails it: [Cases](README.md#cases).
- Why a plan broke the floor: [The safety floor](README.md#the-safety-floor), then the comments in `safety_floor.toml`.
- Which script does what: [The tools](README.md#the-tools), then the script's `--help`.
- How to run the gate, the fault injection or the simulation: [Running it](README.md#running-it).

## Rules for a change here, or to PostMono

PostMono's code lives in [PostHog/postmono](https://github.com/PostHog/postmono), and a change there runs this gate too.
Every point in [Changing PostMono or this gate](README.md#changing-postmono-or-this-gate) holds:

- A change that can move a plan runs the full gate, and its pull request states the summary numbers per tier. A change to how evidence or facts are read also runs `faults.py`.
- A deliberate narrowing is an `accepted_missing` entry with its reason. The old answer of a case stays as recorded.
- A generated or recorded case goes to the private replay corpus, never to `cases/` in this repo.
- Name the corpus only as "the private replay corpus" or `$CORPUS`, never by its repository name, in any file, commit message or pull request.

`simulate.py`, `oracle.py` and `record.py` run code from the revision they build cases from, as you.
Pass `--trust-revision` only for a revision whose diff against master you read ([Running it](README.md#running-it)).

## Tests

From the repo root: `uv run --locked --only-group postmono-test python -m pytest tools/postmono-replay`
