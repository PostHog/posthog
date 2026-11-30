from typing import TypeGuard

from posthog.schema import PropertyGroupFilter, PropertyGroupFilterValue, PropertyOperator

from posthog.hogql import ast
from posthog.hogql.errors import BaseHogQLError
from posthog.hogql.parser import parse_expr
from posthog.hogql.property import property_to_expr
from posthog.hogql.transforms.in_cohort import CohortCompareOperationTraverser

from posthog.hogql_queries.query_context import QueryContext
from posthog.types import AnyPropertyFilter

type PropertiesType = list[AnyPropertyFilter] | PropertyGroupFilter | None


def has_any_property_filters(properties: object) -> TypeGuard[list[AnyPropertyFilter] | PropertyGroupFilter]:
    """Check if properties contain any actual filter values, not just empty group structure."""
    if isinstance(properties, PropertyGroupFilter):
        return any(has_any_property_filters_in_group(value) for value in properties.values)
    if isinstance(properties, list):
        return len(properties) > 0
    return bool(properties)


def has_any_property_filters_in_group(group: PropertyGroupFilterValue) -> bool:
    if not group.values:
        return False

    for value in group.values:
        if isinstance(value, PropertyGroupFilterValue):
            if has_any_property_filters_in_group(value):
                return True
        else:
            return True

    return False


def has_cohort_property(properties: object) -> bool:
    """Recursively check if properties contain cohort filters."""
    if isinstance(properties, list):
        for prop in properties:
            if has_cohort_property(prop):
                return True
    elif isinstance(properties, dict):
        if properties.get("type") == "cohort":
            return True
        # Check nested property groups
        if "values" in properties:
            return has_cohort_property(properties["values"])
    elif getattr(properties, "type", None) == "cohort":
        return True
    else:
        property_values = getattr(properties, "values", None)
        if property_values is not None:
            return has_cohort_property(property_values)

    return False


COHORT_PROPERTY_TYPES = frozenset({"cohort", "static-cohort", "precalculated-cohort"})


def has_negated_cohort_property(value: object) -> bool:
    """Recursively check a JSON-like structure for a cohort filter that excludes the cohort's members."""
    if isinstance(value, list):
        return any(has_negated_cohort_property(item) for item in value)
    if isinstance(value, dict):
        property_type = value.get("type")
        if property_type in COHORT_PROPERTY_TYPES and (
            value.get("negation") or value.get("operator") == PropertyOperator.NOT_IN.value
        ):
            return True
        if property_type == "hogql" and isinstance(value.get("key"), str) and _hogql_has_not_in_cohort(value["key"]):
            return True
        return any(has_negated_cohort_property(item) for item in value.values())
    return False


def _hogql_has_not_in_cohort(expr: str) -> bool:
    try:
        parsed = parse_expr(expr)
    except BaseHogQLError:
        # The query reports the invalid expression itself when it runs.
        return False
    return any(op.op == ast.CompareOperationOp.NotInCohort for op in CohortCompareOperationTraverser(parsed).ops)


class Properties:
    context: QueryContext

    def __init__(
        self,
        context: QueryContext,
    ) -> None:
        self.context = context

    def to_exprs(self) -> list[ast.Expr]:
        exprs: list[ast.Expr] = []

        team, query = self.context.team, self.context.query

        # Filter Test Accounts
        if (
            query.filterTestAccounts
            and isinstance(team.test_account_filters, list)
            and len(team.test_account_filters) > 0
        ):
            for property in team.test_account_filters:
                exprs.append(property_to_expr(property, team))

        # Properties
        if has_any_property_filters(query.properties):
            exprs.append(property_to_expr(query.properties, team))

        return exprs
