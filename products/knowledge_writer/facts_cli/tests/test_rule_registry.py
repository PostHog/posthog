"""Contract tests for the rule registry in `rules.py`: every refusal is a registered rule of a plain level."""

from __future__ import annotations

import ast
from pathlib import Path

from .conftest import CONTESTABLE_RULES, RULES, RuleLevel

TESTS_DIR = Path(__file__).resolve().parent


# Fixture helpers that take a rule id, and the position of that argument.
RULE_ID_ARGUMENT = {"assert_refused": 1, "refusal_token": 0, "skip_entry": 0, "refused_at_verify_skipped_at_settle": 4}


def _asserted_rule_ids() -> list[tuple[str, int, object]]:
    found: list[tuple[str, int, object]] = []
    for test_file in sorted(TESTS_DIR.glob("test_*.py")):
        for node in ast.walk(ast.parse(test_file.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
                continue
            position = RULE_ID_ARGUMENT.get(node.func.id)
            if position is None:
                continue
            arg = node.args[position] if len(node.args) > position else None
            found.append((test_file.name, node.lineno, arg.value if isinstance(arg, ast.Constant) else arg))
    return found


def test_rule_ids_are_unique_and_match_their_keys() -> None:
    assert all(rule.id == key for key, rule in RULES.items())
    assert len({rule.id for rule in RULES.values()}) == len(RULES)


def test_every_rule_states_itself_and_every_must_rule_has_a_resolution() -> None:
    assert all(rule.statement.strip() for rule in RULES.values())
    assert [r.id for r in RULES.values() if r.level == RuleLevel.MUST and not r.resolution.strip()] == []


def test_contestable_rules_are_exactly_the_should_rules() -> None:
    should = {rule.id for rule in RULES.values() if rule.level == RuleLevel.SHOULD}
    assert CONTESTABLE_RULES == should
    assert should == {"claim-unchanged", "structural-over-facts", "no-fact", "outside-roots"}


def test_every_rule_the_suite_asserts_is_registered() -> None:
    asserted = _asserted_rule_ids()
    assert asserted
    assert [(name, line, rule) for name, line, rule in asserted if not isinstance(rule, str) or rule not in RULES] == []
