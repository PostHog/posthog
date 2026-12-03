import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import timedelta
from typing import Any

import pytest
from posthog.test.base import BaseTest, ClickhouseTestMixin, _create_event, flush_persons_and_events

from django.test import SimpleTestCase
from django.utils import timezone

import pytest_asyncio
from parameterized import parameterized
from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from posthog.hogql.query import execute_hogql_query

from posthog.test.persons import create_person

from products.authorization.backend.facade.contracts import Subject
from products.data_catalog.backend.facade.enums import (
    JoinCandidateDropReason,
    JoinCandidateOrigin,
    JoinCandidateStatus,
    JoinCandidateTargetKind,
    RelationshipStatus,
)
from products.data_catalog.backend.logic import join_probe
from products.data_catalog.backend.logic.join_candidates import JoinCandidateSpec, save_join_candidates
from products.data_catalog.backend.logic.join_probe import (
    ProbeMeasures,
    ProbeSource,
    ProbeSummary,
    ResolvedJoin,
    field_name_for,
    is_final,
    judge,
    probe_source,
    sources_to_probe,
)
from products.data_catalog.backend.logic.relationships import accept_proposal, propose_relationship, reject_proposal
from products.data_catalog.backend.models import JoinCandidate, RelationshipProposal
from products.data_catalog.backend.temporal.join_probe.workflows import DataCatalogJoinProbeWorkflow
from products.data_tools.backend.facade.models import DataWarehouseJoin
from products.warehouse_sources.backend.facade.models import DataWarehouseTable, ExternalDataSchema, ExternalDataSource
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType
from products.warehouse_sources.backend.test.utils import create_synced_table_from_rows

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
            (JoinCandidateDropReason.LOW_MATCH_RATE, 13, False),
            (JoinCandidateDropReason.LOW_MATCH_RATE, 14, True),
            (JoinCandidateDropReason.KEY_NOT_UNIQUE, 1, True),
        ]
    )
    def test_is_final(self, reason: JoinCandidateDropReason, probe_count: int, final: bool) -> None:
        assert is_final(reason, probe_count) is final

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
        return probe_source(self.team.id, self.users.source_id)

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

    def test_a_join_that_does_not_match_yet_is_checked_again_the_next_day(self) -> None:
        candidate = self._send_persons()
        assert self._probe() == ProbeSummary(waiting=1)
        self._identify(range(1, 31))
        # The same day, the candidate is not due.
        assert (sources_to_probe(), self._probe()) == ([], ProbeSummary())

        source = ProbeSource(team_id=self.team.id, source_id=self.users.source_id)
        assert sources_to_probe(timezone.now() + timedelta(days=1, minutes=1)) == [source]
        JoinCandidate.objects.for_team(self.team.id).update(last_probed_at=timezone.now() - timedelta(days=1))
        assert self._probe() == ProbeSummary(proposed=1)
        candidate.refresh_from_db()
        assert candidate.probe_count == 2

    def test_a_join_that_never_matches_is_dropped_and_a_new_send_starts_again(self) -> None:
        candidate = self._send(column_name="org_id")
        JoinCandidate.objects.for_team(self.team.id).update(probe_count=join_probe.MAX_PROBES_PER_CANDIDATE - 1)

        assert self._probe() == ProbeSummary(dropped=1)

        candidate.refresh_from_db()
        assert candidate.drop_reason == JoinCandidateDropReason.LOW_MATCH_RATE
        assert not RelationshipProposal.objects.for_team(self.team.id).exists()
        candidate = self._send(column_name="org_id")
        assert (candidate.status, candidate.probe_count, candidate.last_probed_at) == ("pending", 0, None)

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
        broken = self._send(column_name="org_id")
        DataWarehouseTable.objects.filter(team=self.team, external_data_source=self.customers.source).update(
            url_pattern="http://host.docker.internal:19000/posthog/does-not-exist/*.csv"
        )
        self._identify(range(1, 31))
        self._send_persons()

        assert self._probe() == ProbeSummary(proposed=1, waiting=1)

        broken.refresh_from_db()
        assert (broken.status, broken.probe_count) == (JoinCandidateStatus.PENDING, 1)

    @parameterized.expand(["first table", "target table"])
    def test_a_candidate_waits_for_both_tables(self, unsynced: str) -> None:
        self._send()
        schema = self.users if unsynced == "first table" else self.customers
        schema.initial_sync_complete = False
        schema.save()
        assert sources_to_probe() == []

        schema.initial_sync_complete = True
        schema.save()
        assert sources_to_probe() == [ProbeSource(team_id=self.team.id, source_id=self.users.source_id)]

    def test_a_candidate_waits_a_day_for_its_column_but_not_for_its_table(self) -> None:
        column_left_out = self._send(column_name="not_synced")
        table_still_syncing = self._send(target_column_name="email")
        self.customers.initial_sync_complete = False
        self.customers.save()
        self._probe()
        table_still_syncing.refresh_from_db()
        assert table_still_syncing.last_probed_at is None

        self.customers.initial_sync_complete = True
        self.customers.save()

        assert self._probe() == ProbeSummary(waiting=1)
        column_left_out.refresh_from_db()
        assert (column_left_out.status, column_left_out.probe_count) == ("pending", 0)
        assert column_left_out.last_probed_at is not None

    def test_a_candidate_of_a_deleted_source_is_dropped(self) -> None:
        candidate = self._send()
        ExternalDataSource.objects.filter(id=self.customers.source_id).update(deleted=True)

        assert sources_to_probe() == []

        candidate.refresh_from_db()
        assert (candidate.status, candidate.drop_reason) == ("dropped", JoinCandidateDropReason.SOURCE_DELETED)

    def test_a_source_adds_no_proposal_while_its_review_list_is_full(self) -> None:
        self._identify(range(1, 31))
        customer, person = self._send(), self._send_persons()
        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(join_probe, "MAX_OPEN_PROPOSALS_PER_SOURCE", 1)
            assert self._probe() == ProbeSummary(proposed=1)
            # The join to persons goes first, although it was sent last.
            person.refresh_from_db()
            customer.refresh_from_db()
            assert (person.status, customer.status) == ("proposed", "pending")
            assert (sources_to_probe(), self._probe()) == ([], ProbeSummary())

            assert person.proposal is not None
            accept_proposal(person.proposal, self.user)
            assert len(sources_to_probe()) == 1
            assert self._probe() == ProbeSummary(proposed=1)


@pytest_asyncio.fixture
async def environment() -> AsyncIterator[WorkflowEnvironment]:
    async with await WorkflowEnvironment.start_time_skipping() as env:
        yield env


@pytest.mark.asyncio
async def test_a_failed_source_does_not_stop_the_sweep(environment: WorkflowEnvironment) -> None:
    broken, healthy = uuid.UUID(int=1), uuid.UUID(int=2)

    @activity.defn(name="data-catalog-join-probe-list-sources")
    async def list_sources() -> list[ProbeSource]:
        return [ProbeSource(team_id=1, source_id=broken), ProbeSource(team_id=2, source_id=healthy)]

    @activity.defn(name="data-catalog-join-probe-source")
    async def probe(input: ProbeSource) -> ProbeSummary:
        if input.source_id == broken:
            raise ApplicationError("boom", non_retryable=True)
        return ProbeSummary(proposed=2, waiting=1)

    async with Worker(
        environment.client,
        task_queue="test-data-catalog-join-probe",
        workflows=[DataCatalogJoinProbeWorkflow],
        activities=[list_sources, probe],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        result = await environment.client.execute_workflow(
            DataCatalogJoinProbeWorkflow.run,
            id=str(uuid.uuid4()),
            task_queue="test-data-catalog-join-probe",
            execution_timeout=timedelta(minutes=1),
        )

    assert result == {"sources": 2, "failed": 1, "proposed": 2, "waiting": 1, "dropped": 0}
