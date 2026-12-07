# Stamphog decisions

Why some behaviors are the way they are.
[AGENTS.md](AGENTS.md) holds the invariants, and this file holds the reasoning behind decisions that are not invariants on their own.

## 2026-12-07: Familiarity covers modified code only

STRONG familiarity counts as independent assurance in risky territory only when it covers the change.
It covers the change when the PR modifies at least `FAMILIARITY_MIN_MODIFIED_LINES` existing lines and its new lines (added lines over the whole diff, minus the modified lines blame measured) do not outnumber the modified lines.
Deletions that blame skips, such as lockfiles, oversize files and files past the cap, do not offset added lines, because they add nothing to the familiarity.
The check is in `_familiarity_covers_change` in `packages/pr-approval-agent/reviewer.py`, applied where the pipeline caps the reviewer's assurance facts.

**Why:** the STRONG band is blame overlap on the base-side lines a PR modifies.
Added lines have no history, so a band computed over a handful of modified lines says nothing about a large block of new code next to them.

**Kept as is:** how familiarity is measured and its thresholds.
Blame overlap stays the only STRONG criterion, as calibrated on the Jul 2026 backtest, and `_parse_diff` still leaves added lines out of the measurement.
The band is still shown to the reviewer as before; only its weight as assurance changed.

**Trade-off:** risky areas are free text and name no files, so the added-line count covers the whole diff, tests included.
A familiar author who modifies a little code and adds many new lines anywhere in the PR escalates where it used to approve.
The modified count is pooled across files too, so edits to the author's own lines in one file cover up to as many new lines in another.
That errs toward a human review.
