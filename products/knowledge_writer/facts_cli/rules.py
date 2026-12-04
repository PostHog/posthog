"""RFC 2119 rule registry for the `facts` CLI: every refusal names one registered rule."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum

# Every refusal names one rule from RULES in stderr as `<level>:<id>`, for example `must:quote-in-symbol`.
# Levels follow RFC 2119. A MUST rule can never be waived, so it always has a resolution, the legal move that
# satisfies it. A SHOULD rule refuses by default and may be waived by one exception from `facts contest`.


class RuleLevel(str, Enum):
    MUST = "must"
    SHOULD = "should"

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, kw_only=True, slots=True)
class Rule:
    id: str
    level: RuleLevel
    statement: str
    resolution: str


RULES: Mapping[str, Rule] = {
    rule.id: rule
    for rule in (
        Rule(
            id="role-required",
            level=RuleLevel.MUST,
            statement="Every command except query and impact runs with a caller role.",
            resolution="Set FACTS_STAGE to the caller's stage.",
        ),
        Rule(
            id="role-not-permitted",
            level=RuleLevel.MUST,
            statement="A role runs only the commands it is allowed to run.",
            resolution="Run the command as a role that may run it.",
        ),
        Rule(
            id="reason-required",
            level=RuleLevel.MUST,
            statement="Every binding, removal and exception carries a non-blank reason.",
            resolution="Give the reason with --why.",
        ),
        Rule(
            id="docs-base-present",
            level=RuleLevel.MUST,
            statement="Docs changes are measured from an explicit docs base commit, never the docs HEAD.",
            resolution="Pass --docs-base or set FACTS_DOCS_BASE.",
        ),
        Rule(
            id="diff-required",
            level=RuleLevel.MUST,
            statement="A proposal, or an update that adds a new pin, is checked against the diff of the change.",
            resolution="Pass --diff or set FACTS_DIFF, or keep the update on its existing symbols.",
        ),
        Rule(
            id="source-present",
            level=RuleLevel.MUST,
            statement="The server verifies a form against its own source checkout.",
            resolution="Point SOURCE_REPO_DIR at the source checkout.",
        ),
        Rule(
            id="quote-in-symbol",
            level=RuleLevel.MUST,
            statement="A pin's quote is verbatim text inside the pinned symbol.",
            resolution="Quote a line copied from the pinned symbol.",
        ),
        Rule(
            id="port-format",
            level=RuleLevel.MUST,
            statement=(
                "Every port declaration must have the form <kind>:<dir>:<key> with dir in "
                "emit, handle, read, write, or guard."
            ),
            resolution="Pass --port <kind>:<dir>:<key> with a valid direction.",
        ),
        Rule(
            id="not-new",
            level=RuleLevel.MUST,
            statement="A proposal, or a new pin on an update, lies on a line the diff adds.",
            resolution="Pin code the change adds, or cite an existing fact.",
        ),
        Rule(
            id="duplicate",
            level=RuleLevel.MUST,
            statement="A proposal does not repeat a live fact's repo, path, symbol and quote.",
            resolution="Cite the existing fact.",
        ),
        Rule(
            id="moves-fact",
            level=RuleLevel.MUST,
            statement="An update pins only the fact's own symbols, unless one of them is gone.",
            resolution=(
                "Keep the update on the fact's own symbols and propose a new fact on the new code, or retire the "
                "fact with --replaced-by once its quote has left its symbol."
            ),
        ),
        Rule(
            id="not-invalidated",
            level=RuleLevel.MUST,
            statement="Only a fact the change invalidated is updated.",
            resolution="Leave the fresh fact as it is.",
        ),
        Rule(
            id="still-supported",
            level=RuleLevel.MUST,
            statement="A fact is retired only when no pin's quote is still inside its symbol.",
            resolution="Edit the fact to match its code, or leave it live.",
        ),
        Rule(
            id="unhandled-fact",
            level=RuleLevel.MUST,
            statement="Every stale or gone fact pinned in a file the diff touches is edited or retired in the run.",
            resolution="Edit the fact, or retire it.",
        ),
        Rule(
            id="unreconciled-fact",
            level=RuleLevel.MUST,
            statement="A binding cites only facts that are fresh, or proposed or edited by this run.",
            resolution="Edit the fact in this run, cite another fact, or keep the text through no-fact.",
        ),
        Rule(
            id="unknown-fact",
            level=RuleLevel.MUST,
            statement="An edit, retirement, or binding names a fact in the server's ledger or staged by the run.",
            resolution="Cite or update a fact code that exists in the ledger or is proposed by this run.",
        ),
        Rule(
            id="line-on-page",
            level=RuleLevel.MUST,
            statement="A binding targets a non-blank line on the page.",
            resolution="Bind a line that holds the text.",
        ),
        Rule(
            id="binding-text-on-page",
            level=RuleLevel.MUST,
            statement="A binding's text is the text on the page at its lines.",
            resolution="Re-bind the piece as it reads on the page.",
        ),
        Rule(
            id="unattributed-text",
            level=RuleLevel.MUST,
            statement=(
                "Every piece new or changed since the docs base, and every deleted piece that carries a claim, is "
                "bound, declared structural, or declared removed by this run."
            ),
            resolution="Bind the piece, declare it structural, or declare its removal.",
        ),
        Rule(
            id="claim-unresolved",
            level=RuleLevel.MUST,
            statement=(
                "A contradicted claim on a fact the run edits, or pinned in a file the diff touches, is re-bound to "
                "facts with changed text, declared structural after its text changed, removed, or kept unchanged "
                "through claim-unchanged."
            ),
            resolution=(
                "Rewrite and re-bind the claim, rewrite and declare it structural, remove it, or re-bind it "
                "unchanged with a claim-unchanged exception."
            ),
        ),
        Rule(
            id="claim-stranded",
            level=RuleLevel.MUST,
            statement="A claim left with no fact by a retirement is resolved in the same run.",
            resolution=(
                "Re-bind the claim to facts, remove it, or, when its sentence is still true but no fact can back it, "
                "bind it with no codes and contest no-fact for its claim id."
            ),
        ),
        Rule(
            id="removal-text-gone",
            level=RuleLevel.MUST,
            statement="A removal names a claim whose own piece is gone from the page.",
            resolution="Delete the claim's text before declaring the removal.",
        ),
        Rule(
            id="claim-not-moved",
            level=RuleLevel.MUST,
            statement="An existing claim is not moved onto other text while its own text is on the page.",
            resolution="Bind the other text as a new claim.",
        ),
        Rule(
            id="new-on-existing-text",
            level=RuleLevel.MUST,
            statement="A binding marked new does not sit on a piece that already carries a claim in the server's ledger.",
            resolution="Re-bind the existing claim instead.",
        ),
        Rule(
            id="unknown-claim",
            level=RuleLevel.MUST,
            statement="A binding marked existing names a claim in the server's ledger.",
            resolution="Mark the binding as new.",
        ),
        Rule(
            id="cannot-waive",
            level=RuleLevel.MUST,
            statement="An exception names a SHOULD rule.",
            resolution="Resolve the MUST rule with its own resolution.",
        ),
        Rule(
            id="unused-exception",
            level=RuleLevel.MUST,
            statement="Every exception in a form matches a violation in that form.",
            resolution="Drop the unused exception with `facts contest <rule> --target <target> --withdraw`.",
        ),
        Rule(
            id="claim-unchanged",
            level=RuleLevel.SHOULD,
            statement=(
                "A stale, contradicted or unbound claim is rewritten with substantive text changes before it is "
                "re-bound to facts."
            ),
            resolution="Rewrite the claim's text.",
        ),
        Rule(
            id="structural-over-facts",
            level=RuleLevel.SHOULD,
            statement="A claim that cites facts is declared structural only after its text changes.",
            resolution="Rewrite the text, or keep citing facts.",
        ),
        Rule(
            id="no-fact",
            level=RuleLevel.SHOULD,
            statement="Every piece that states code behaviour is bound to facts.",
            resolution="Bind the piece to facts.",
        ),
        Rule(
            id="outside-roots",
            level=RuleLevel.SHOULD,
            statement="A run changes docs only under its product's docs roots.",
            resolution="Leave docs outside the roots to their own product.",
        ),
    )
}

CONTESTABLE_RULES: frozenset[str] = frozenset(rule.id for rule in RULES.values() if rule.level == RuleLevel.SHOULD)


def refusal_token(rule_id: str) -> str:
    rule = RULES[rule_id]
    return f"{rule.level.value}:{rule.id}"


def format_refusal(rule_id: str, detail: str = "") -> str:
    rule = RULES[rule_id]
    token = f"{rule.level.value}:{rule.id}"
    prefix = f"{token} [{detail}]" if detail else token
    if rule.resolution:
        return f"{prefix}: {rule.statement} {rule.resolution}"
    return f"{prefix}: {rule.statement}"
