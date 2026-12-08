"""Relationship proposal lifecycle -- promote a reviewed join into a real DataWarehouseJoin.

Proposals are deduped undirected (a->b and b->a share a fingerprint), so a rejection blocks the pair
in both orientations forever. Accepting re-validates the join keys and runs a live probe (a blessed
join is a demonstrated-working join) before creating exactly one join under a row lock.
"""

import json
import hashlib
from typing import TYPE_CHECKING, Optional

from django.db import (
    IntegrityError,
    connection as db_connection,
    transaction,
)
from django.db.models import QuerySet
from django.utils import timezone

from rest_framework.exceptions import ValidationError

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.database.lazy_join_tags import DATA_WAREHOUSE, DATA_WAREHOUSE_EXPERIMENTS
from posthog.hogql.database.models import LazyJoin
from posthog.hogql.database.schema.information_schema import references_denied_table
from posthog.hogql.database.utils import get_join_field_chain
from posthog.hogql.database.warehouse_join_resolvers import data_warehouse_resolver_params
from posthog.hogql.errors import (
    ExposedHogQLError,
    SyntaxError as HogQLSyntaxError,
)
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.query_tagging import Feature, Product, tag_queries
from posthog.errors import ExposedCHQueryError
from posthog.exceptions_capture import capture_exception
from posthog.models import Team, User

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.data_modeling.backend.facade.api import deleted_saved_query_names
from products.data_tools.backend.facade.models import DataWarehouseJoin
from products.warehouse_sources.backend.facade.api import all_queryable_table_keys, unqueryable_table_names

from ..facade.enums import RelationshipStatus
from ..metrics import DatabaseBuildTrigger, record_relationship_probe, relationship_probe_outcome_for
from ..models import JoinCandidate, RelationshipProposal
from .analytics import (
    RELATIONSHIP_ACCEPTED_EVENT,
    RELATIONSHIP_PROPOSED_EVENT,
    RELATIONSHIP_REJECTED_EVENT,
    capture_relationship_event,
)
from .exceptions import CatalogConflict
from .metrics import cached_denied_tables, denied_tables_for_user

if TYPE_CHECKING:
    from rest_framework.request import Request

# A join from code to people targets the HogQL persons table, which is not a warehouse table.
PERSONS_TABLE = "persons"


def relationship_fingerprint(source_name: str, source_key: str, joining_name: str, joining_key: str) -> str:
    endpoints = sorted(
        [
            [source_name, _canonicalize_join_key(source_key)],
            [joining_name, _canonicalize_join_key(joining_key)],
        ]
    )
    return hashlib.sha256(json.dumps(endpoints, sort_keys=True).encode()).hexdigest()


def _canonicalize_join_key(key: str) -> str:
    try:
        return parse_expr(key).to_hogql()
    except HogQLSyntaxError as error:
        raise ValidationError({"keys": f"Invalid HogQL join key: {error}"}) from error


def _validate_tables_exist(team: Team, user: Optional[User], *table_names: str) -> None:
    database = Database.create_for(team_id=team.id, user=user, trigger=DatabaseBuildTrigger.RELATIONSHIP_TABLES)
    for name in table_names:
        if not database.has_table(name):
            raise ValidationError({"table": f"Table '{name}' not found. Check system.information_schema.tables."})


def propose_relationship(
    *,
    team: Team,
    user: Optional[User],
    source_table_name: str,
    source_table_key: str,
    joining_table_name: str,
    joining_table_key: str,
    field_name: str,
    configuration: Optional[dict] = None,
    reasoning: str = "",
    evidence: Optional[dict] = None,
    request: "Request | None" = None,
) -> RelationshipProposal:
    # Propose-time existence check so hallucinated/typo'd tables never reach the review queue.
    _validate_tables_exist(team, user, source_table_name, joining_table_name)
    proposal = create_proposal(
        team=team,
        user=user,
        source_table_name=source_table_name,
        source_table_key=source_table_key,
        joining_table_name=joining_table_name,
        joining_table_key=joining_table_key,
        field_name=field_name,
        configuration=configuration,
        reasoning=reasoning,
        evidence=evidence,
    )
    capture_relationship_event(RELATIONSHIP_PROPOSED_EVENT, proposal, team=team, user=user, request=request)
    return proposal


def create_proposal(
    *,
    team: Team,
    user: Optional[User],
    source_table_name: str,
    source_table_key: str,
    joining_table_name: str,
    joining_table_key: str,
    field_name: str,
    configuration: Optional[dict] = None,
    reasoning: str = "",
    evidence: Optional[dict] = None,
) -> RelationshipProposal:
    """Store a proposal between two tables that the caller knows to exist. The caller reports the event."""
    fingerprint = relationship_fingerprint(source_table_name, source_table_key, joining_table_name, joining_table_key)
    existing = RelationshipProposal.objects.for_team(team.id).filter(undirected_fingerprint=fingerprint).first()
    if existing is not None:
        raise CatalogConflict(
            detail=f"A proposal for this join pair already exists (status: {existing.status}).",
            extra={"proposal_id": str(existing.id)},
        )

    try:
        with transaction.atomic():
            proposal = RelationshipProposal.objects.for_team(team.id).create(
                team=team,
                source_table_name=source_table_name,
                source_table_key=source_table_key,
                joining_table_name=joining_table_name,
                joining_table_key=joining_table_key,
                field_name=field_name,
                configuration=configuration or {},
                reasoning=reasoning,
                evidence=evidence or {},
                undirected_fingerprint=fingerprint,
                created_by=user,
            )
    except IntegrityError:
        # A concurrent reverse-orientation proposal won the fingerprint (the DB constraint kills the
        # race the logic check alone cannot).
        existing = RelationshipProposal.objects.for_team(team.id).filter(undirected_fingerprint=fingerprint).first()
        raise CatalogConflict(
            detail="A proposal for this join pair already exists.",
            extra={"proposal_id": str(existing.id) if existing else None},
        )

    return proposal


def accept_proposal(
    proposal: RelationshipProposal, user: Optional[User], request: "Request | None" = None
) -> RelationshipProposal:
    with transaction.atomic():
        # Serialize concurrent accepts of this proposal.
        proposal = RelationshipProposal.objects.for_team(proposal.team_id).select_for_update().get(pk=proposal.pk)
        if proposal.status == RelationshipStatus.ACCEPTED and proposal.created_join_id:
            return proposal
        if proposal.status == RelationshipStatus.REJECTED:
            raise ValidationError({"status": "This proposal was rejected and cannot be accepted."})

        _acquire_accessor_lock(proposal)
        existing_join = _get_exact_existing_join(proposal)
        _probe_join(proposal, user, existing_join=existing_join)
        join = existing_join or _create_join(proposal, user)

        proposal.status = RelationshipStatus.ACCEPTED
        proposal.reviewed_by = user
        proposal.reviewed_at = timezone.now()
        proposal.created_join = join
        proposal.save()

    capture_relationship_event(
        RELATIONSHIP_ACCEPTED_EVENT,
        proposal,
        team=proposal.team,
        user=user,
        request=request,
        extra={"join_reused": existing_join is not None},
    )
    return proposal


def _probe_join(
    proposal: RelationshipProposal, user: Optional[User], *, existing_join: Optional[DataWarehouseJoin]
) -> None:
    """Prove the join works by running SELECT {joined_field} FROM {source} LIMIT 10 through it."""
    try:
        _execute_probe(proposal, user, existing_join=existing_join)
    except ValidationError:
        record_relationship_probe("join_invalid")
        raise
    except (ExposedHogQLError, ExposedCHQueryError) as e:
        record_relationship_probe(relationship_probe_outcome_for(e))
        raise ValidationError({"join": f"The join does not work: {e}"})
    except Exception as e:
        record_relationship_probe(relationship_probe_outcome_for(e))
        capture_exception(e)
        raise ValidationError({"join": "The join could not be validated against the data."})
    record_relationship_probe("ok")


def _execute_probe(
    proposal: RelationshipProposal, user: Optional[User], *, existing_join: Optional[DataWarehouseJoin]
) -> None:
    database = Database.create_for(team_id=proposal.team_id, user=user, trigger=DatabaseBuildTrigger.RELATIONSHIP_PROBE)
    from_field = get_join_field_chain(proposal.source_table_key)
    to_field = get_join_field_chain(proposal.joining_table_key)
    if from_field is None or to_field is None:
        raise ValidationError({"keys": "Join keys must be field expressions."})

    source_table = database.get_table(proposal.source_table_name)
    joining_table = database.get_table(proposal.joining_table_name)
    existing_field = source_table.fields.get(proposal.field_name)
    if existing_field is not None and existing_join is None:
        raise ValidationError(
            {"field_name": f"'{proposal.field_name}' is already a field on '{proposal.source_table_name}'."}
        )
    # Mirror the resolver selection Database uses when it materializes the real join, so the
    # probe exercises the same code path -- otherwise an experiments-optimized join is probed with
    # the plain equality resolver and an invalid experiments_timestamp_key survives review.
    configuration = proposal.configuration if isinstance(proposal.configuration, dict) else {}
    use_experiments = bool(proposal.joining_table_name == "events" and configuration.get("experiments_optimized"))
    source_table.fields["_catalog_probe"] = LazyJoin(
        from_field=from_field,
        to_field=to_field,
        join_table=joining_table,
        resolver=DATA_WAREHOUSE_EXPERIMENTS if use_experiments else DATA_WAREHOUSE,
        resolver_params=data_warehouse_resolver_params(
            source_table_key=proposal.source_table_key,
            joining_table_key=proposal.joining_table_key,
            joining_table_name=proposal.joining_table_name,
            configuration=proposal.configuration,
            override_join_type="INNER JOIN",
        ),
    )
    validation_query = parse_select(
        "SELECT {to_field} FROM {source_table_name} LIMIT 10",
        placeholders={
            "to_field": ast.Field(chain=["_catalog_probe", *to_field]),
            "source_table_name": parse_expr(proposal.source_table_name),
        },
    )
    tag_queries(product=Product.DATA_CATALOG, feature=Feature.QUERY)
    execute_hogql_query(query=validation_query, team=proposal.team, context=HogQLContext(database=database, user=user))


def _acquire_accessor_lock(proposal: RelationshipProposal) -> None:
    lock_key = f"data-catalog-relationship:{proposal.team_id}:{proposal.source_table_name}:{proposal.field_name}"
    lock_id = int.from_bytes(hashlib.sha256(lock_key.encode()).digest()[:8], byteorder="big", signed=True)
    with db_connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [lock_id])


def _get_exact_existing_join(proposal: RelationshipProposal) -> Optional[DataWarehouseJoin]:
    joins = list(
        DataWarehouseJoin.objects.filter(
            team_id=proposal.team_id, source_table_name=proposal.source_table_name, field_name=proposal.field_name
        ).exclude(deleted=True)
    )
    exact_matches = [
        join
        for join in joins
        if join.source_table_key == proposal.source_table_key
        and join.joining_table_name == proposal.joining_table_name
        and join.joining_table_key == proposal.joining_table_key
        and _normalize_configuration(join.configuration) == _normalize_configuration(proposal.configuration)
    ]
    if len(exact_matches) == len(joins):
        return exact_matches[0] if exact_matches else None
    if joins:
        raise ValidationError(
            {"field_name": f"'{proposal.field_name}' is already a join field on '{proposal.source_table_name}'."}
        )
    return None


def _normalize_configuration(configuration: object) -> object:
    return configuration if isinstance(configuration, dict) else {}


def _create_join(proposal: RelationshipProposal, user: Optional[User]) -> DataWarehouseJoin:
    return DataWarehouseJoin.objects.create(
        team=proposal.team,
        source_table_name=proposal.source_table_name,
        source_table_key=proposal.source_table_key,
        joining_table_name=proposal.joining_table_name,
        joining_table_key=proposal.joining_table_key,
        field_name=proposal.field_name,
        configuration=proposal.configuration,
        created_by=user,
    )


def reject_proposal(
    proposal: RelationshipProposal, user: Optional[User], reason: str = "", request: "Request | None" = None
) -> RelationshipProposal:
    with transaction.atomic():
        proposal = RelationshipProposal.objects.for_team(proposal.team_id).select_for_update().get(pk=proposal.pk)
        if proposal.status == RelationshipStatus.REJECTED:
            return proposal
        if proposal.status != RelationshipStatus.PROPOSED:
            raise ValidationError({"status": "Only proposed relationships can be rejected."})
        proposal.status = RelationshipStatus.REJECTED
        proposal.reviewed_by = user
        proposal.reviewed_at = timezone.now()
        proposal.rejection_reason = reason
        proposal.save()

    capture_relationship_event(
        RELATIONSHIP_REJECTED_EVENT,
        proposal,
        team=proposal.team,
        user=user,
        request=request,
        extra={"has_rejection_reason": bool(reason)},
    )
    return proposal


def relationships_visible_to_user(
    team: Team, user: User, user_access_control: UserAccessControl, *, use_cache: bool = True
) -> QuerySet[RelationshipProposal]:
    """The team's proposals, without the ones on a table that the user cannot read.

    A proposal names its tables and keys, and its evidence can hold sampled values, whoever wrote it. With
    ``use_cache``, the result can be up to ten minutes behind an access change.
    """
    proposals = relationships_for_team(team)
    # Evidence comes from queries, so a person without query access sees no proposal.
    if not authorization.check(
        resource=Resource(type=ResourceType.QUERY, project_id=team.id),
        action=Action.VIEW,
        subject=Subject(user_id=user.id),
    ):
        return proposals.none()
    tables_by_id = {
        str(proposal_id): tables
        for proposal_id, *tables in proposals.values_list("id", "source_table_name", "joining_table_name")
    }
    if not tables_by_id:
        return proposals.none()
    if use_cache:
        denied = cached_denied_tables(
            team, user, user_access_control, kind="relationships", referenced_tables_by_id=tables_by_id
        )
    else:
        denied = denied_tables_for_user(team, user, user_access_control)
    measured = {
        str(proposal_id)
        for proposal_id in JoinCandidate.objects.for_team(team.id)
        .filter(proposal_id__isnull=False)
        .values_list("proposal_id", flat=True)
    }
    # A deleted table leaves the names that the access rules know, so a proposal on it stays hidden. A measured
    # proposal also has to name tables that exist now.
    gone = unqueryable_table_names(team.id) | deleted_saved_query_names(team.id)
    known = _known_table_names(team) if measured else set()
    readable = [
        proposal_id
        for proposal_id, (table, target) in tables_by_id.items()
        if not references_denied_table([table, target], denied)
        and table not in gone
        and target not in gone
        # A person can write a join from persons, and a sent candidate can then link to it, so persons is known on
        # either side.
        and (proposal_id not in measured or all(name in known or name == PERSONS_TABLE for name in (table, target)))
    ]
    # The returned query runs later. A proposal stored until then has no access decision, so it stays out.
    return proposals.filter(id__in=readable)


def _known_table_names(team: Team) -> set[str]:
    return {
        name for table in all_queryable_table_keys(team.id).values() for name in (table.row_name, table.queryable_key)
    }


def relationships_for_team(team: Team) -> QuerySet[RelationshipProposal]:
    return RelationshipProposal.objects.for_team(team.id).order_by("-created_at")
