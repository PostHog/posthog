# postmono-posthog

PostHog's adapter for PostMono.
[README.md](README.md) holds everything about it. This file only says where to read and which rules bind a change here.

## Where to read

- Why a pull request ran or skipped backend tests, where its plan is, and how to force a full run: [My PR ran unexpected tests](README.md#my-pr-ran-unexpected-tests), then [Stages](README.md#stages).
- How the plan job, the fallback and the kill switches work: [How it runs in CI](README.md#how-it-runs-in-ci).
- What each reader fills from which source: [Readers](README.md#readers), and [Keys only the adapter reads](README.md#keys-only-the-adapter-reads) for the `postmono.toml` keys the core never sees.
- An edit to `.depot/workflows/ci-backend.yml` near a `# postmono:` marker, a filter group or a Django argv array: [Editing the workflow safely](README.md#editing-the-workflow-safely).
- A new or changed evidence producer: [Evidence envelope](README.md#evidence-envelope), and the core's evidence formats in its [reference](https://github.com/PostHog/postmono/blob/main/REFERENCE.md#evidence).

## Rules for a change here, to `postmono.toml`, or to a source a reader parses

- No reader returns a partial list. A reader that cannot read its source raises, so no model is written and CI falls back to the full run ([Readers](README.md#readers)).
- The adapter uses the standard library only, so it runs before any environment sync.
- A change that can move a plan builds the model, runs `postmono check`, and runs the replay gate, which runs outside this repo next to the recorded CI runs it replays (team-devex runs it); the pull request states its numbers. A reader change also gets a model diff ([Reviewing a reader change](README.md#reviewing-a-reader-change)).

## Tests

From the repo root: `uv run --locked --only-group postmono-test python -m pytest tools/postmono-posthog`
