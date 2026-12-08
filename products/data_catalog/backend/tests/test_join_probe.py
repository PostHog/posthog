from collections.abc import Mapping, Sequence
from typing import Any

import pytest
from posthog.test.base import BaseTest, ClickhouseTestMixin, _create_event, flush_persons_and_events
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import SimpleTestCase
from django.utils import timezone

from parameterized import parameterized

from posthog.schema import HogQLQueryResponse

from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.client.limit import ConcurrencyLimitExceeded
from posthog.constants import AvailableFeature
from posthog.exceptions import (
    ClickHouseAtCapacity,
    ClickHouseClusterMemoryLimitExceeded,
    ClickHouseQueryMemoryLimitExceeded,
    ClickHouseQueryTimeOut,
)
from posthog.models import OrganizationMembership, Team
from posthog.test.persons import create_person

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.access_control.backend.models.access_control import AccessControl
from products.authorization.backend.facade.contracts import Subject
from products.data_catalog.backend.facade.enums import (
    JoinCandidateDropReason,
    JoinCandidateOrigin,
    JoinCandidateStatus,
    JoinCandidateTargetKind,
    RelationshipStatus,
)
from products.data_catalog.backend.logic import join_probe, metrics
from products.data_catalog.backend.logic.join_candidates import JoinCandidateSpec, save_join_candidates
from products.data_catalog.backend.logic.join_probe import (
    ProbeIncomplete,
    ProbeMeasures,
    ProbeSummary,
    ResolvedJoin,
    _SourceProber,
    field_name_for,
    judge,
    probe_candidates,
)
from products.data_catalog.backend.logic.pending_review import pending_review_counts
from products.data_catalog.backend.logic.relationships import (
    accept_proposal,
    propose_relationship,
    reject_proposal,
    relationships_visible_to_user,
)
from products.data_catalog.backend.models import JoinCandidate, RelationshipProposal
from products.data_catalog.backend.tasks import tasks as data_catalog_tasks
from products.data_catalog.backend.tasks.tasks import MAX_PROBE_SLOT_WAITS, probe_join_candidates_task
from products.data_tools.backend.facade.models import DataWarehouseJoin
from products.warehouse_sources.backend.facade.catalog_hints import synced_source_tables
from products.warehouse_sources.backend.facade.models import DataWarehouseTable, ExternalDataSchema, ExternalDataSource
from products.warehouse_sources.backend.facade.testing import create_synced_table_from_rows
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType

TABLE, PERSONS = JoinCandidateTargetKind.TABLE, JoinCandidateTargetKind.PERSONS
TEXT: dict[str, str | bool] = {"hogql": "StringDatabaseField", "clickhouse": "Nullable(String)", "valid": True}
# The app writes an empty string for a user without the ID.
REQUIRED_TEXT: dict[str, str | bool] = {**TEXT, "clickhouse": "String"}
NUMBER: dict[str, str | bool] = {"hogql": "IntegerDatabaseField", "clickhouse": "Nullable(Int64)", "valid": True}


def _join(**changes: Any) -> ResolvedJoin:
    fields: dict[str, Any] = {
        "origin": JoinCandidateOrigin.VENDOR_ID,
        "target_kind": TABLE,
        "table": "postgres.users",
        "column": "customer_id",
        "target_table": "stripe.customers",
        "target_column": "id",
        **changes,
    }
    return ResolvedJoin(**fields)


def _measures(sampled: int, matched: int, rows_per_key: int = 1) -> ProbeMeasures:
    return ProbeMeasures(
        scanned_rows=sampled, empty_rows=0, sampled_keys=sampled, matched_keys=matched, max_rows_per_key=rows_per_key
    )


class TestProbeRules(SimpleTestCase):
    @parameterized.expand(
        [
            ("enough matches", _measures(100, 80), TABLE, None),
            ("too few matches", _measures(100, 79), TABLE, JoinCandidateDropReason.LOW_MATCH_RATE),
            ("people from another environment", _measures(100, 50), PERSONS, None),
            ("other people", _measures(100, 49), PERSONS, JoinCandidateDropReason.LOW_MATCH_RATE),
            ("small sample", _measures(19, 19), TABLE, JoinCandidateDropReason.TOO_FEW_KEYS),
            ("two rows for one key", _measures(100, 100, 2), TABLE, JoinCandidateDropReason.KEY_NOT_UNIQUE),
        ]
    )
    def test_judge(
        self,
        _name: str,
        measures: ProbeMeasures,
        target_kind: JoinCandidateTargetKind,
        reason: JoinCandidateDropReason | None,
    ) -> None:
        assert judge(measures, target_kind) == reason

    @parameterized.expand(
        [
            ("from the column", _join(), set(), "customer"),
            ("column name taken", _join(), {"customer"}, "customers"),
            ("no id suffix", _join(column="vendor"), set(), "customers"),
            ("everything taken", _join(), {"customer", "customers"}, None),
            ("persons", _join(target_kind=PERSONS, target_table="persons"), set(), "person"),
            ("person taken", _join(target_kind=PERSONS, target_table="persons"), {"person"}, "posthog_person"),
        ]
    )
    def test_field_name_for(self, _name: str, join: ResolvedJoin, taken: set[str], field_name: str | None) -> None:
        assert field_name_for(join, taken) == field_name


class TestJoinProbe(ClickhouseTestMixin, BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.users = self._synced(
            ExternalDataSourceType.POSTGRES,
            "public.users",
            "postgres_users",
            {"id": NUMBER, "stripe_customer_id": REQUIRED_TEXT, "org_id": NUMBER},
            [(n, f"cus_{n}" if n <= 30 else "", n) for n in range(1, 41)],
        )
        self.customers = self._synced(
            ExternalDataSourceType.STRIPE,
            "Customer",
            "stripe_customer",
            {"id": TEXT, "email": TEXT},
            [(f"cus_{n}", f"{n}@example.com") for n in range(1, 31)],
        )

    def _synced(
        self,
        source_type: ExternalDataSourceType,
        schema_name: str,
        table_name: str,
        columns: Mapping[str, Mapping[str, str | bool]],
        rows: Sequence[Sequence[object]],
        source: ExternalDataSource | None = None,
    ) -> ExternalDataSchema:
        synced = create_synced_table_from_rows(
            self.team,
            source_type=source_type,
            schema_name=schema_name,
            table_name=table_name,
            columns=columns,
            rows=rows,
            descriptions={},
            test_bucket="data-catalog-join-probe",
        )
        schema = ExternalDataSchema.objects.select_related("source", "table").get(table_id=synced.table_id)
        if source is not None:
            schema.source = source
            schema.save()
            DataWarehouseTable.objects.filter(id=synced.table_id).update(external_data_source=source)
        return schema

    def _send(self, **changes: Any) -> JoinCandidate:
        fields: dict[str, Any] = {
            "table_name": self.users.name,
            "column_name": "stripe_customer_id",
            "target_kind": TABLE,
            "origin": JoinCandidateOrigin.VENDOR_ID,
            "target_source_id": self.customers.source_id,
            "target_table_name": self.customers.name,
            "target_column_name": "id",
            **changes,
        }
        save_join_candidates(
            team_id=self.team.id,
            source_id=self.users.source_id,
            candidates=[JoinCandidateSpec(**fields)],
            user=self.user,
            subject=Subject(user_id=self.user.id),
        )
        return JoinCandidate.objects.for_team(self.team.id).get(
            table_name=fields["table_name"],
            column_name=fields["column_name"],
            target_table_name=fields["target_table_name"],
            target_column_name=fields["target_column_name"],
        )

    def _send_persons(self) -> JoinCandidate:
        return self._send(
            column_name="id",
            target_kind=PERSONS,
            origin=JoinCandidateOrigin.IDENTIFY,
            target_source_id=None,
            target_table_name="",
            target_column_name="",
        )

    def _probe(self) -> ProbeSummary:
        pending = JoinCandidate.objects.for_team(self.team.id).filter(status=JoinCandidateStatus.PENDING)
        return probe_candidates(
            self.team.id, self.users.source_id, list(pending.values_list("id", flat=True)), user_id=self.user.id
        )

    def _identify(self, ids: Sequence[int]) -> None:
        for n in ids:
            create_person(team=self.team, distinct_ids=[f"anonymous-{n}", str(n)], properties={"plan": f"plan-{n}"})
            _create_event(team=self.team, event="$identify", distinct_id=str(n), timestamp=timezone.now())
        flush_persons_and_events()

    def _rows(self, query: str) -> list[Any]:
        return execute_hogql_query(query, team=self.team).results

    def test_a_join_to_another_source_is_proposed_and_works_once_accepted(self) -> None:
        candidate = self._send()

        assert self._probe() == ProbeSummary(proposed=1)

        candidate.refresh_from_db()
        proposal = candidate.proposal
        assert proposal is not None
        assert (candidate.status, proposal.status) == (JoinCandidateStatus.PROPOSED, RelationshipStatus.PROPOSED)
        assert proposal.evidence == {
            "origin": "vendor_id",
            "sampled_keys": 30,
            "matched_keys": 30,
            "match_rate": 1.0,
            "empty_rate": 0.25,
        }
        accept_proposal(proposal, self.user)
        assert self._rows("SELECT id, stripe_customer.email FROM postgres.users WHERE id IN (7, 35) ORDER BY id") == [
            (7, "7@example.com"),
            (35, None),
        ]

    def test_a_join_to_persons_is_measured_from_identified_people_and_works_once_accepted(self) -> None:
        # 22 of the 40 users used the app since it sends events, and 2 people come from another environment.
        self._identify([*range(1, 23), 901, 902])
        candidate = self._send_persons()

        assert self._probe() == ProbeSummary(proposed=1)

        candidate.refresh_from_db()
        assert candidate.proposal is not None
        assert candidate.proposal.evidence["sampled_keys"] == 24
        assert candidate.proposal.evidence["matched_keys"] == 22
        accept_proposal(candidate.proposal, self.user)
        # Each user has two distinct IDs, and still one row.
        assert self._rows("SELECT id, person.properties.plan FROM postgres.users WHERE id IN (5, 30) ORDER BY id") == [
            (5, "plan-5"),
            (30, None),
        ]

    @parameterized.expand(
        [
            ("too few people", {"column_name": "id"}, JoinCandidateDropReason.TOO_FEW_KEYS),
            ("other values", {"column_name": "org_id"}, JoinCandidateDropReason.LOW_MATCH_RATE),
        ]
    )
    def test_a_join_that_does_not_match_is_dropped_and_a_new_send_checks_it_again(
        self, _name: str, changes: dict[str, Any], reason: JoinCandidateDropReason
    ) -> None:
        def send() -> JoinCandidate:
            return self._send_persons() if changes["column_name"] == "id" else self._send(**changes)

        candidate = send()

        assert self._probe() == ProbeSummary(dropped=1)

        candidate.refresh_from_db()
        assert (candidate.status, candidate.drop_reason) == (JoinCandidateStatus.DROPPED, reason)
        assert not RelationshipProposal.objects.for_team(self.team.id).exists()
        assert (send().status, self._probe()) == (JoinCandidateStatus.PENDING, ProbeSummary(dropped=1))

    def test_a_target_key_with_two_rows_is_dropped(self) -> None:
        invoices = self._synced(
            ExternalDataSourceType.STRIPE,
            "Invoice",
            "stripe_invoice",
            {"id": TEXT, "customer": TEXT},
            [(f"in_{n}", f"cus_{(n % 30) + 1}") for n in range(60)],
            source=self.customers.source,
        )
        candidate = self._send(target_table_name=invoices.name, target_column_name="customer")

        assert self._probe() == ProbeSummary(dropped=1)

        candidate.refresh_from_db()
        assert candidate.drop_reason == JoinCandidateDropReason.KEY_NOT_UNIQUE

    @parameterized.expand(["saved join", "foreign key"])
    def test_a_join_that_already_works_is_dropped_without_a_query(self, kind: str) -> None:
        if kind == "saved join":
            DataWarehouseJoin.objects.create(
                team=self.team,
                # The reverse direction, with the first table under its stored name.
                source_table_name="stripe.customer",
                source_table_key="id",
                joining_table_name="postgres_users",
                joining_table_key="stripe_customer_id",
                field_name="app_user",
            )
            candidate = self._send()
        else:
            # HogQL adds a join for an `org_id` column when the source has an `orgs` table.
            orgs = self._synced(
                ExternalDataSourceType.POSTGRES,
                "public.orgs",
                "postgres_orgs",
                {"id": NUMBER},
                [(n,) for n in range(1, 41)],
                source=self.users.source,
            )
            self.users.sync_type_config = {
                "schema_metadata": {
                    "foreign_keys": [{"column": "org_id", "target_table": "orgs", "target_column": "id"}]
                }
            }
            self.users.save()
            candidate = self._send(
                column_name="org_id",
                origin=JoinCandidateOrigin.ORM,
                target_source_id=self.users.source_id,
                target_table_name=orgs.name,
            )

        assert self._probe() == ProbeSummary(dropped=1)

        candidate.refresh_from_db()
        assert candidate.drop_reason == JoinCandidateDropReason.ALREADY_JOINED

    def test_a_join_that_a_person_rejected_is_not_proposed_again(self) -> None:
        proposal = propose_relationship(
            team=self.team,
            user=self.user,
            source_table_name="stripe.customer",
            source_table_key="id",
            joining_table_name="postgres.users",
            joining_table_key="stripe_customer_id",
            field_name="app_user",
        )
        reject_proposal(proposal, self.user)
        candidate = self._send()

        self._probe()

        candidate.refresh_from_db()
        assert (candidate.status, candidate.proposal_id) == (JoinCandidateStatus.PROPOSED, proposal.id)
        assert RelationshipProposal.objects.for_team(self.team.id).count() == 1

    def test_a_rejected_proposal_leaves_room_for_another(self) -> None:
        self._identify(range(1, 31))
        with patch.object(join_probe, "MAX_OPEN_PROPOSALS_PER_SOURCE", 1):
            first = self._send()
            self._probe()
            first.refresh_from_db()
            assert first.proposal is not None
            reject_proposal(first.proposal, self.user)
            self._send_persons()

            assert self._probe() == ProbeSummary(proposed=1)

    def test_two_open_proposals_never_take_the_same_field(self) -> None:
        accounts = self._synced(
            ExternalDataSourceType.POSTGRES,
            "public.accounts",
            "postgres_accounts",
            {"id": TEXT},
            [(f"cus_{n}",) for n in range(1, 31)],
            source=self.users.source,
        )
        self._send()
        self._send(target_source_id=self.users.source_id, target_table_name=accounts.name)

        assert self._probe() == ProbeSummary(proposed=2)

        proposals = RelationshipProposal.objects.for_team(self.team.id).order_by("created_at")
        assert [proposal.field_name for proposal in proposals] == ["stripe_customer", "accounts"]
        for proposal in proposals:
            accept_proposal(proposal, self.user)

    def test_a_probe_error_does_not_stop_the_other_candidates(self) -> None:
        broken = self._send()
        # ClickHouse cannot read `cus_1` as a number, so the lookup query fails.
        DataWarehouseTable.objects.filter(team=self.team, external_data_source=self.customers.source).update(
            columns={"id": NUMBER, "email": TEXT}
        )
        self._identify(range(1, 31))
        self._send_persons()

        assert self._probe() == ProbeSummary(proposed=1, dropped=1)

        broken.refresh_from_db()
        assert broken.drop_reason == JoinCandidateDropReason.PROBE_FAILED

    @parameterized.expand(["first table", "target table", "target source deleted"])
    def test_a_candidate_without_synced_data_stays_pending(self, missing: str) -> None:
        candidate = self._send()
        if missing == "target source deleted":
            ExternalDataSource.objects.filter(id=self.customers.source_id).update(deleted=True)
        else:
            schema = self.users if missing == "first table" else self.customers
            schema.initial_sync_complete = False
            schema.save()

        assert self._probe() == ProbeSummary(waiting=1)

        candidate.refresh_from_db()
        assert (candidate.status, candidate.drop_reason) == (JoinCandidateStatus.PENDING, "")

    def test_a_send_checks_only_its_own_joins(self) -> None:
        earlier = self._send()
        with self.captureOnCommitCallbacks(execute=True):
            later = self._send(target_column_name="email")

        earlier.refresh_from_db()
        later.refresh_from_db()
        assert (earlier.status, later.status) == (JoinCandidateStatus.PENDING, JoinCandidateStatus.DROPPED)

    def test_a_cluster_out_of_memory_keeps_the_batch_for_the_retry(self) -> None:
        self._identify(range(1, 31))
        candidates = [self._send(), self._send_persons()]
        busy = MagicMock(side_effect=ClickHouseClusterMemoryLimitExceeded())

        with patch.object(join_probe, "execute_hogql_query", busy), pytest.raises(ProbeIncomplete):
            self._probe()

        # The check stops at the first refusal instead of sending the next query.
        assert busy.call_count == 1
        for candidate in candidates:
            candidate.refresh_from_db()
            assert candidate.status == JoinCandidateStatus.PENDING

    @parameterized.expand(
        [("time limit", ClickHouseQueryTimeOut), ("memory limit", ClickHouseQueryMemoryLimitExceeded)]
    )
    def test_a_query_over_the_probe_limits_drops_the_join(self, _name: str, error: type[Exception]) -> None:
        candidate = self._send()

        with patch.object(join_probe, "execute_hogql_query", side_effect=error()):
            assert self._probe() == ProbeSummary(dropped=1)

        candidate.refresh_from_db()
        assert candidate.drop_reason == JoinCandidateDropReason.PROBE_FAILED

    def test_a_self_hosted_instance_reports_no_proposal(self) -> None:
        self._send()

        with (
            patch.object(join_probe, "is_cloud", return_value=False),
            patch.object(join_probe, "ph_scoped_capture") as capture,
        ):
            assert self._probe() == ProbeSummary(proposed=1)

        assert not capture.called

    def test_a_candidate_settled_during_the_check_leaves_no_proposal(self) -> None:
        candidate = self._send()
        real = join_probe._SourceProber._propose

        def settled_by_another_run(prober: Any, *args: Any, **kwargs: Any) -> Any:
            JoinCandidate.objects.for_team(self.team.id).filter(id=candidate.id).update(
                status=JoinCandidateStatus.DROPPED, drop_reason=JoinCandidateDropReason.PROBE_FAILED
            )
            return real(prober, *args, **kwargs)

        with patch.object(join_probe._SourceProber, "_propose", autospec=True, side_effect=settled_by_another_run):
            assert self._probe() == ProbeSummary(dropped=1)

        assert not RelationshipProposal.objects.for_team(self.team.id).exists()

    def test_a_temporary_error_keeps_the_join_for_the_next_run(self) -> None:
        self._identify(range(1, 31))
        customer, person = self._send(), self._send_persons()
        real = join_probe.execute_hogql_query

        def busy_for_the_vendor_join(*args: Any, **kwargs: Any) -> HogQLQueryResponse:
            if "stripe_customer_id" in kwargs["query"].to_hogql():
                raise ClickHouseAtCapacity()
            return real(*args, **kwargs)

        with patch.object(join_probe, "execute_hogql_query", side_effect=busy_for_the_vendor_join):
            with pytest.raises(ProbeIncomplete):
                self._probe()

        customer.refresh_from_db()
        person.refresh_from_db()
        assert (customer.status, person.status) == (JoinCandidateStatus.PENDING, JoinCandidateStatus.PROPOSED)
        assert self._probe() == ProbeSummary(proposed=1)

    def test_overlapping_checks_never_take_the_same_field(self) -> None:
        accounts = self._synced(
            ExternalDataSourceType.POSTGRES,
            "public.accounts",
            "postgres_accounts",
            {"id": TEXT},
            [(f"cus_{n}",) for n in range(1, 31)],
            source=self.users.source,
        )
        first = self._send()
        second = self._send(target_source_id=self.users.source_id, target_table_name=accounts.name)
        # Both checks start before either one stores a proposal.
        probers = [_SourceProber(self.team, self.user, self.users.source_id) for _ in range(2)]
        for prober, candidate in zip(probers, (first, second)):
            tables = synced_source_tables(self.team.id, join_probe._table_names([candidate]))
            join = join_probe._resolve(candidate, tables)
            assert join is not None
            prober.settle(candidate, join)

        names = RelationshipProposal.objects.for_team(self.team.id).values_list("field_name", flat=True)
        assert sorted(names) == ["accounts", "stripe_customer"]

    @parameterized.expand([("allowed", "viewer", "proposed"), ("denied", "none", "dropped")])
    def test_the_check_reads_what_its_sender_may_read(self, _name: str, level: str, status: str) -> None:
        candidate = self._send()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        AccessControl.objects.create(
            team=self.team, resource="warehouse_table", resource_id=str(self.customers.table_id), access_level=level
        )

        with patch("posthog.hogql.database.database._evaluate_warehouse_access_control_flag", return_value=True):
            self._probe()

        candidate.refresh_from_db()
        assert candidate.status == status

    def test_a_check_waits_for_a_free_slot_without_using_a_retry(self) -> None:
        another_team_id = Team.objects.create(organization=self.organization).id
        started: list[int] = []

        def run(team_id: int) -> None:
            args = [team_id, str(self.users.source_id), [], self.user.id]
            probe_join_candidates_task.apply(args=args, retries=4, throw=True)

        def check(team_id: int, *_args: Any, **_kwargs: Any) -> None:
            started.append(team_id)
            if len(started) <= 2:
                run(self.team.id)
            if len(started) == 2:
                run(another_team_id)

        with (
            patch.object(join_probe, "probe_candidates", side_effect=check),
            patch.object(probe_join_candidates_task, "apply_async") as send_again,
        ):
            run(self.team.id)

        # Two checks of one project run at the same time, and the third one starts again later.
        assert started == [self.team.id, self.team.id, another_team_id]
        assert [call.kwargs["args"][0] for call in send_again.call_args_list] == [self.team.id]
        assert send_again.call_args.kwargs["retries"] == 4
        assert send_again.call_args.kwargs["kwargs"] == {"slot_waits": 1}

    def test_a_check_stops_waiting_for_a_slot_after_the_last_free_wait(self) -> None:
        args = [self.team.id, str(self.users.source_id), [], self.user.id]
        with (
            patch.object(data_catalog_tasks, "_probe_join_candidates", side_effect=ConcurrencyLimitExceeded("busy")),
            patch.object(probe_join_candidates_task, "apply_async") as send_again,
        ):
            probe_join_candidates_task.apply(args=args, kwargs={"slot_waits": MAX_PROBE_SLOT_WAITS - 1}, throw=True)
            assert send_again.call_args.kwargs["kwargs"] == {"slot_waits": MAX_PROBE_SLOT_WAITS}

            # The wait now counts as a retry, and the task has no retries left.
            send_again.reset_mock()
            with pytest.raises(ConcurrencyLimitExceeded):
                probe_join_candidates_task.apply(
                    args=args, kwargs={"slot_waits": MAX_PROBE_SLOT_WAITS}, retries=6, throw=True
                )
            send_again.assert_not_called()

    def test_a_run_that_takes_too_long_leaves_the_rest_for_the_next_run(self) -> None:
        candidate = self._send()
        with patch.object(join_probe, "MAX_SECONDS_PER_RUN", -1), pytest.raises(ProbeIncomplete):
            self._probe()

        candidate.refresh_from_db()
        assert candidate.status == JoinCandidateStatus.PENDING

    @parameterized.expand(
        [
            ("camel_case", "stripeCustomerId", "Customer", "Id", "stripe.customer.id"),
            # PostHog shows the `customer` column of a Stripe subscription as `customer_id`.
            ("renamed_by_posthog", "stripe_customer_id", "Subscription", "customer", "stripe.subscription.customer_id"),
        ]
    )
    def test_a_column_is_found_under_its_synced_name(
        self, _name: str, column: str, target: str, target_column: str, expected: str
    ) -> None:
        self._synced(
            ExternalDataSourceType.STRIPE,
            "Subscription",
            "stripe_subscription",
            {"id": TEXT, "customer": TEXT},
            [(f"sub_{n}", f"cus_{n}") for n in range(1, 31)],
            source=self.customers.source,
        )
        candidate = self._send(column_name=column, target_table_name=target, target_column_name=target_column)

        assert self._probe() == ProbeSummary(proposed=1)

        candidate.refresh_from_db()
        assert candidate.proposal is not None
        assert candidate.proposal.source_table_key == "stripe_customer_id"
        assert f"{candidate.proposal.joining_table_name}.{candidate.proposal.joining_table_key}" == expected

    @parameterized.expand([("longest key", 255, "proposed", ""), ("text", 256, "dropped", "too_few_keys")])
    def test_long_text_is_not_a_key(self, _name: str, length: int, status: str, drop_reason: str) -> None:
        values = [f"{n:03d}".ljust(length, "x") for n in range(1, 31)]
        notes = self._synced(
            ExternalDataSourceType.POSTGRES,
            "public.notes",
            "postgres_notes",
            {"body": TEXT},
            [(value,) for value in values],
            source=self.users.source,
        )
        copies = self._synced(
            ExternalDataSourceType.POSTGRES,
            "public.copies",
            "postgres_copies",
            {"body": TEXT},
            [(value,) for value in values],
            source=self.users.source,
        )
        candidate = self._send(
            table_name=notes.name,
            column_name="body",
            target_source_id=self.users.source_id,
            target_table_name=copies.name,
            target_column_name="body",
        )

        self._probe()

        candidate.refresh_from_db()
        assert (candidate.status, candidate.drop_reason) == (status, drop_reason)

    def test_a_column_that_did_not_sync_frees_its_place(self) -> None:
        candidate = self._send(column_name="invented_id")

        assert self._probe() == ProbeSummary(dropped=1)

        assert not JoinCandidate.objects.for_team(self.team.id).filter(id=candidate.id).exists()

    @parameterized.expand(
        [
            ("query", "query", False, "none"),
            ("project", "project", True, "none"),
            ("catalog edit", "data_catalog", False, "viewer"),
        ]
    )
    def test_a_sender_who_lost_access_gets_no_check(self, _name: str, resource: str, by_id: bool, level: str) -> None:
        candidate = self._send()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        AccessControl.objects.create(
            team=self.team, resource=resource, resource_id=str(self.team.id) if by_id else None, access_level=level
        )

        assert self._probe() == ProbeSummary(waiting=1)

        candidate.refresh_from_db()
        assert candidate.status == JoinCandidateStatus.PENDING

    def test_match_counts_are_hidden_from_a_reader_without_query_access(self) -> None:
        self._send()
        self._probe()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        AccessControl.objects.create(team=self.team, resource="query", access_level="none")

        access = UserAccessControl(user=self.user, team=self.team)
        assert list(relationships_visible_to_user(self.team, self.user, access)) == []

    def test_a_proposal_that_a_person_wrote_on_a_deleted_table_stays_hidden(self) -> None:
        propose_relationship(
            team=self.team,
            user=self.user,
            source_table_name="stripe.customer",
            source_table_key="id",
            joining_table_name="postgres.users",
            joining_table_key="stripe_customer_id",
            field_name="app_user",
        )
        access = UserAccessControl(user=self.user, team=self.team)
        assert len(relationships_visible_to_user(self.team, self.user, access)) == 1

        DataWarehouseTable.objects.filter(external_data_source_id=self.customers.source_id).update(deleted=True)
        cache.clear()

        assert list(relationships_visible_to_user(self.team, self.user, access)) == []

    def test_match_counts_of_a_deleted_table_stay_hidden(self) -> None:
        self._send()
        self._probe()
        access = UserAccessControl(user=self.user, team=self.team)
        assert len(relationships_visible_to_user(self.team, self.user, access)) == 1

        DataWarehouseTable.objects.filter(external_data_source_id=self.customers.source_id).update(deleted=True)
        cache.clear()

        assert list(relationships_visible_to_user(self.team, self.user, access)) == []

    def test_a_source_of_a_child_environment_is_checked_in_that_environment(self) -> None:
        project_team = self.team
        self.team = Team.objects.create(
            organization=self.organization, project=self.project, parent_team=project_team, name="Child environment"
        )
        self.users = self._synced(
            ExternalDataSourceType.POSTGRES,
            "public.users",
            "postgres_users",
            {"id": NUMBER, "stripe_customer_id": TEXT},
            [(n, f"cus_{n}") for n in range(1, 31)],
        )
        self.customers = self._synced(
            ExternalDataSourceType.STRIPE,
            "Customer",
            "stripe_customer",
            {"id": TEXT},
            [(f"cus_{n}",) for n in range(1, 31)],
        )

        with self.captureOnCommitCallbacks(execute=True):
            candidate = self._send()

        candidate.refresh_from_db()
        assert (candidate.team_id, candidate.status) == (project_team.id, JoinCandidateStatus.PROPOSED)

    def test_match_counts_are_hidden_from_a_reader_without_table_access(self) -> None:
        self._send()
        access = UserAccessControl(user=self.user, team=self.team)
        read_before_the_check = relationships_visible_to_user(self.team, self.user, access)
        self._probe()
        proposal = RelationshipProposal.objects.for_team(self.team.id).get()
        assert list(read_before_the_check) == []
        for denied, visible in ((set(), [proposal]), ({"stripe.customer"}, [])):
            cache.clear()
            with patch.object(metrics, "denied_tables_for_user", return_value=denied) as build:
                assert list(relationships_visible_to_user(self.team, self.user, access)) == visible
                assert pending_review_counts(self.team, self.user, access).relationships == len(visible)
                assert build.call_count == 1

    def test_a_source_adds_no_proposal_while_its_review_list_is_full(self) -> None:
        self._identify(range(1, 31))
        customer, person = self._send(), self._send_persons()
        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(join_probe, "MAX_OPEN_PROPOSALS_PER_SOURCE", 1)
            assert self._probe() == ProbeSummary(proposed=1, waiting=1)
            # The join to persons goes first, although it was sent last.
            person.refresh_from_db()
            customer.refresh_from_db()
            assert (person.status, customer.status) == ("proposed", "pending")
            assert self._probe() == ProbeSummary(waiting=1)

            assert person.proposal is not None
            accept_proposal(person.proposal, self.user)
            assert self._probe() == ProbeSummary(proposed=1)
