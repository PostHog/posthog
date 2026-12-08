from posthog.schema import CohortPropertyFilter, PropertyOperator, RecordingsQuery

from posthog.hogql import ast
from posthog.hogql.parser import parse_select

from posthog.models import Team

from products.session_replay.backend.queries.sub_queries.base_query import SessionRecordingsListingBaseQuery
from products.session_replay.backend.queries.utils import is_anonymous_cohort_fix_enabled, poe_is_active


class CohortPropertyGroupsSubQuery(SessionRecordingsListingBaseQuery):
    """
    Builds a subquery that filters distinct_ids based on cohort membership.

    Uses LEFT JOIN instead of IN/NOT IN subqueries for better performance with large datasets.
    The IN/NOT IN pattern causes ClickHouse to load all cohort member IDs into RAM,
    which can cause OOM errors for large cohorts or when filtering "NOT IN" a small cohort
    against a large user base.

    The JOIN-based approach allows ClickHouse to use more efficient join algorithms
    (hash join, merge join) and doesn't require loading all IDs into memory upfront.

    When the anonymous-user cohort fix is enabled and PoE is active, this subquery is
    skipped entirely — ReplayFiltersEventsSubQuery handles cohort filtering against the
    events table instead, which correctly preserves anonymous events (events whose
    person_id is not in person_distinct_id2).
    """

    def __init__(self, team: Team, query: RecordingsQuery):
        super().__init__(team, query)

    def get_query(self) -> ast.SelectQuery | ast.SelectSetQuery | None:
        cohort_filters = self._extract_cohort_filters()
        if not cohort_filters:
            return None

        # Hand the cohort filter off to ReplayFiltersEventsSubQuery when we can.
        # That path filters against the events table (so events whose person_id isn't
        # in person_distinct_id2 are still considered), but it only works for AND queries
        # because its NOT-IN handling rides on _negative_blocklist_query, which no-ops on OR.
        if poe_is_active(self._team) and self._query.operand != "OR" and is_anonymous_cohort_fix_enabled(self._team):
            return None

        return self._build_join_based_query(cohort_filters)

    def _extract_cohort_filters(self) -> list[tuple[int, bool, bool, int]]:
        """
        Extract cohort filter info from query properties.
        Returns list of (cohort_id, is_negated, is_static, version) tuples.
        """
        cohort_filters: list[tuple[int, bool, bool, int]] = []

        props = [prop for prop in self._query.properties or [] if isinstance(prop, CohortPropertyFilter)]
        if not props:
            return cohort_filters
        from products.cohorts.backend.facade import (  # noqa: PLC0415 -- cohorts imports back into replay
            api as cohorts_api,
        )

        versions = cohorts_api.cohort_filter_versions(
            project_id=self._team.project_id, cohort_ids=[prop.value for prop in props]
        )

        for prop in props:
            cohort = versions.get(prop.value)
            if cohort is None:
                continue
            is_negated = prop.operator == PropertyOperator.NOT_IN
            cohort_filters.append((prop.value, is_negated, cohort.is_static, cohort.version))

        return cohort_filters

    def _build_join_based_query(
        self, cohort_filters: list[tuple[int, bool, bool, int]]
    ) -> ast.SelectQuery | ast.SelectSetQuery | None:
        """
        Build a query that uses LEFT JOINs instead of IN/NOT IN subqueries.

        For IN cohort: LEFT JOIN and filter WHERE cohort.matched = 1
        For NOT IN cohort: LEFT JOIN and filter WHERE cohort.matched != 1

        Filters by cohort_id (and version for dynamic) inside the subquery,
        joins only on person_id. HogQL automatically adds team_id filtering.
        """
        join_clauses: list[str] = []
        where_conditions: list[str] = []
        member_conditions: list[str] = []
        placeholders: dict[str, ast.Expr] = {
            "team_id": ast.Constant(value=self._team.pk),
        }

        for idx, (cohort_id, is_negated, is_static, version) in enumerate(cohort_filters):
            alias = f"cohort_{idx}"
            cohort_id_placeholder = f"cohort_id_{idx}"
            placeholders[cohort_id_placeholder] = ast.Constant(value=cohort_id)

            # HogQL automatically adds team_id filter, so we only need cohort_id (and version)
            if is_static:
                # DISTINCT because `person_static_cohort` can hold repeated rows for the same member
                # (its sort key includes a per-row UUID), which would fan out through the LEFT JOIN.
                subquery = f"(SELECT DISTINCT person_id, 1 AS matched FROM static_cohort_people WHERE cohort_id = {{{cohort_id_placeholder}}})"
                member_conditions.append(
                    f"person_id IN (SELECT person_id FROM static_cohort_people WHERE cohort_id = {{{cohort_id_placeholder}}})"
                )
            else:
                version_placeholder = f"version_{idx}"
                placeholders[version_placeholder] = ast.Constant(value=version)
                subquery = f"(SELECT person_id, 1 AS matched FROM raw_cohort_people WHERE cohort_id = {{{cohort_id_placeholder}}} AND version = {{{version_placeholder}}})"
                member_conditions.append(
                    f"person_id IN (SELECT person_id FROM raw_cohort_people WHERE cohort_id = {{{cohort_id_placeholder}}} AND version = {{{version_placeholder}}})"
                )

            join_clauses.append(f"LEFT JOIN {subquery} AS {alias} ON {alias}.person_id = pdi.person_id")

            if is_negated:
                where_conditions.append(f"ifNull({alias}.matched, 0) != 1")
            else:
                where_conditions.append(f"{alias}.matched = 1")

        if self.property_operand == "AND":
            combined_where = " AND ".join(where_conditions)
        else:
            combined_where = " OR ".join(f"({cond})" for cond in where_conditions)

        # Without a prefilter, the argMax aggregation below holds every distinct_id of the team in memory.
        # When all filters are IN, a distinct_id can only match if one of its rows points at a cohort member,
        # so the aggregation can skip the other distinct_ids. The aggregation still reads all rows of the kept
        # distinct_ids, so a distinct_id that moved out of the cohort resolves to its current person.
        # NOT IN must keep every distinct_id, because a person outside the cohort matches it.
        distinct_id_prefilter = ""
        if not any(is_negated for _, is_negated, _, _ in cohort_filters):
            distinct_id_prefilter = f"AND distinct_id IN (SELECT distinct_id FROM raw_person_distinct_ids WHERE {' OR '.join(member_conditions)})"

        query_template = f"""
        SELECT pdi.distinct_id AS distinct_id
        FROM (
            SELECT
                distinct_id,
                argMax(person_id, version) AS person_id,
                argMax(is_deleted, version) AS is_deleted
            FROM raw_person_distinct_ids
            WHERE team_id = {{team_id}}
            {distinct_id_prefilter}
            GROUP BY distinct_id
            HAVING is_deleted = 0
        ) AS pdi
        {" ".join(join_clauses)}
        WHERE {combined_where}
        """

        return parse_select(query_template, placeholders)
