from collections import defaultdict
from collections.abc import Callable
from itertools import batched
from typing import cast

from posthog.schema import CachedHogQLQueryResponse, HogQLQuery, HogQLQueryResponse

from posthog.hogql import ast
from posthog.hogql.database.database import Database
from posthog.hogql.timings import HogQLTimings

from posthog.clickhouse.query_tagging import Feature, Product, get_query_tag_value, tags_context
from posthog.clickhouse.workload import Workload
from posthog.hogql_queries.hogql_query_runner import HogQLQueryRunner
from posthog.hogql_queries.query_runner import ExecutionMode
from posthog.models.person.util import get_distinct_ids_for_persons, get_person_ids_and_uuids_by_uuids

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.customer_analytics.backend.facade.contracts import PersonAccount, PersonAccounts
from products.customer_analytics.backend.logic.account_persons import AccountPersonsReader, MembershipTableReferences
from products.customer_analytics.backend.models.account import Account

MAX_ALIASES_PER_PERSON = 100
MAX_ALIASES_PER_REQUEST = 5_000
MEMBERSHIP_QUERY_BATCH_SIZE = 500


def get_person_distinct_ids(team_id: int, person_ids: list[int]) -> dict[int, list[str]]:
    distinct_ids_by_person: dict[int, list[str]] = {}
    remaining = MAX_ALIASES_PER_REQUEST
    offset = 0
    fetch_limit = MAX_ALIASES_PER_PERSON + 1
    while offset < len(person_ids) and remaining >= fetch_limit:
        batch_size = min(50, remaining // fetch_limit)
        batch = person_ids[offset : offset + batch_size]
        first_pages = get_distinct_ids_for_persons(team_id, batch, limit_per_person=fetch_limit)
        for person_id in batch:
            distinct_ids = first_pages.get(person_id, [])
            remaining -= len(distinct_ids)
            if len(distinct_ids) <= MAX_ALIASES_PER_PERSON:
                distinct_ids_by_person[person_id] = distinct_ids
        offset += len(batch)
    return distinct_ids_by_person


class AccountPersonMembershipsCatalog:
    def __init__(self) -> None:
        self._database: Database | None = None

    def get_database(self, build_database: Callable[[], Database]) -> Database:
        if self._database is None:
            self._database = build_database()
        return self._database


class AccountPersonMembershipsQueryRunner(HogQLQueryRunner):
    def __init__(
        self, *, query: HogQLQuery, reader: AccountPersonsReader, catalog: AccountPersonMembershipsCatalog
    ) -> None:
        self._catalog = catalog
        super().__init__(query=query, team=reader.team, workload=Workload.ONLINE, user=reader.user)

    def _create_database(self, *, timings: HogQLTimings | None = None, trigger: str) -> Database:
        def build_database() -> Database:
            database = Database.create_for_posthog_tables(self.team, modifiers=self.modifiers, timings=timings)
            database.user_access_control = self.user_access_control
            return database

        if trigger == "shared_kill_switch":
            return build_database()
        return self._catalog.get_database(build_database)

    def to_query(self) -> ast.SelectQuery | ast.SelectSetQuery:
        query = super().to_query()
        MembershipTableReferences().visit(query)
        assert (
            isinstance(query, ast.SelectQuery)
            and query.select_from is not None
            and query.select_from.next_join is not None
        )
        # HogQL reparsing drops the alias before GLOBAL JOIN, so add the modifier after parsing.
        query.select_from.next_join.join_type = "GLOBAL INNER JOIN"
        return query


def list_membership_keys(
    reader: AccountPersonsReader,
    person_ids: list[str],
    distinct_ids: tuple[str, ...],
    *,
    catalog: AccountPersonMembershipsCatalog,
) -> list[tuple[str, list[str]]]:
    query = reader.parse_membership_query(
        """
        SELECT pdi.person_id, groupUniqArray(membership.group_key)
        FROM posthog.person_group_membership AS membership
        INNER JOIN (
            SELECT distinct_id, argMax(person_id, version) AS person_id
            FROM raw_person_distinct_ids
            WHERE distinct_id IN {distinct_ids}
            GROUP BY distinct_id
            HAVING argMax(is_deleted, version) = 0 AND person_id IN {person_ids}
        ) AS pdi ON membership.distinct_id = pdi.distinct_id
        WHERE membership.group_type_index = {group_type_index}
            AND membership.distinct_id IN {distinct_ids}
        GROUP BY pdi.person_id
        LIMIT 500
        """,
        placeholders={
            "distinct_ids": ast.Tuple(exprs=[ast.Constant(value=distinct_id) for distinct_id in sorted(distinct_ids)]),
            "person_ids": ast.Tuple(exprs=[ast.Constant(value=person_id) for person_id in person_ids]),
            "group_type_index": ast.Constant(value=reader.group_type_index),
        },
    )
    with tags_context(product=Product.CUSTOMER_ANALYTICS, feature=Feature.ACCOUNTS):
        runner = AccountPersonMembershipsQueryRunner(
            query=HogQLQuery(query=query.to_hogql()), reader=reader, catalog=catalog
        )
        runner.is_query_service = get_query_tag_value("access_method") == "personal_api_key"
        response = runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS, user=reader.user)
    assert isinstance(response, (HogQLQueryResponse, CachedHogQLQueryResponse))
    return cast(list[tuple[str, list[str]]], response.results or [])


def list_person_accounts(
    reader: AccountPersonsReader, person_ids: list[str], access: UserAccessControl
) -> list[PersonAccounts]:
    if reader.group_key is None:
        return []
    persons = get_person_ids_and_uuids_by_uuids(reader.team.pk, person_ids)
    request_order = {uuid: index for index, uuid in enumerate(person_ids)}
    persons.sort(key=lambda person: request_order[person[1]])
    membership_keys: defaultdict[str, set[str]] = defaultdict(set)
    distinct_ids_by_person = get_person_distinct_ids(reader.team.pk, [person_id for person_id, _ in persons])
    resolved_person_ids = [str(uuid) for person_id, uuid in persons if person_id in distinct_ids_by_person]
    distinct_ids = (distinct_id for aliases in distinct_ids_by_person.values() for distinct_id in aliases)
    catalog = AccountPersonMembershipsCatalog()
    for batch in batched(distinct_ids, MEMBERSHIP_QUERY_BATCH_SIZE, strict=False):
        for person_id, batch_keys in list_membership_keys(reader, resolved_person_ids, batch, catalog=catalog):
            membership_keys[person_id].update(batch_keys)
    rows = [(person_id, keys) for person_id, keys in membership_keys.items() if reader.group_key in keys]
    keys = {key for _, group_keys in rows for key in group_keys}
    accounts = access.filter_queryset_by_access_level(
        Account.objects.for_team(reader.team.pk).filter(external_id__in=keys)
    ).values_list("external_id", "id", "name")
    account_by_key: dict[str, PersonAccount] = {
        key: {"id": str(account_id), "name": name} for key, account_id, name in accounts if key is not None
    }
    return [
        {
            "person_id": str(person_id),
            "accounts": sorted(
                [account_by_key[key] for key in group_keys if key in account_by_key],
                key=lambda account: (account["name"].casefold(), account["id"]),
            ),
        }
        for person_id, group_keys in rows
    ]
