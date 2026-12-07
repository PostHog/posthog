"""Claim a NotebookNodeRun's RUNNING -> terminal transition and report it exactly once.

Every lane that finishes a run funnels through `finish_node_run`: the direct (hogql)
lane's pollers and grace-expiry watchdog, the kernel lane's watchdog below, dispatch
failures (the run view and the Temporal mark-failed activity), and the interrupt
endpoints. The sandbox callback is the one deliberate exception — it upserts losing
deliveries too, so a late real result can overwrite an interrupt placeholder — and keeps
its own block in sql_v2_callback.py.
"""

from typing import Any
from uuid import UUID

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone

import structlog
from rest_framework.exceptions import PermissionDenied

from posthog.hogql.database.database import access_controlled_posthog_tables

from posthog.constants import AvailableFeature, UserType
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.organization_domain import OrganizationDomain
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.user import User
from posthog.query_status_access import credential_denied_read_scopes
from posthog.scopes.catalog import translate_renamed_scopes
from posthog.scopes.checks import scopes_not_covered

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.notebooks.backend.models import KernelRuntime, Notebook, NotebookNodeRun
from products.notebooks.backend.sql_v2 import find_running_runtime
from products.notebooks.backend.sql_v2_concurrency import release_run_slots, renew_run_slots
from products.notebooks.backend.sql_v2_metrics import OUTCOME_TIMED_OUT, outcome_for_status, record_node_run_terminal
from products.security.backend.facade.api import access_refused
from products.security.backend.facade.contracts import SubjectInput as SecuritySubject
from products.security.backend.facade.enums import Surface as SecuritySurface

logger = structlog.get_logger(__name__)

# How long a RUNNING kernel run may go **without observable progress** before a watchdog
# fails it. The kernel lane's analogue of DIRECT_RUN_RESULT_GRACE_SECONDS, and necessarily
# wider, because one cell can spend a long time in the kernel before it reports anything.
#
# This is a gap budget, not a total-runtime budget, and the distinction is load-bearing. A
# python node materializes one input per referenced upstream node, one after another, each
# with its own 11 minute data-plane deadline, and only then executes, for hours when it trains
# a model. No fixed total-runtime budget can hold. `touch_run_progress` re-anchors the clock on
# every input the kernel fetches and on every heartbeat it sends while a cell executes, so what
# must fit here is the longest gap between two signs of life — one input's wait — rather than
# their sum.
KERNEL_RUN_RESULT_GRACE_SECONDS = 20 * 60


def finish_node_run(
    run: NotebookNodeRun,
    status: NotebookNodeRun.Status,
    *,
    error: str | None,
    envelope: dict | None = None,
    outcome: str | None = None,
) -> bool:
    """Move a RUNNING `run` to a terminal state; return whether this call won the transition.

    Guarded on the current status so concurrent finishers are idempotent and a completed
    query can never overwrite an interrupt. Refreshes `run` either way so the caller
    always sees the row that won. The winner reports the run's terminal metrics, labeled
    `outcome` when the status alone undersells it (the direct lane's watchdog expiry is a
    timeout, not a user error). `envelope` is only written when given — a RUNNING row has
    none yet, and interrupts and failures must not invent one.
    """
    fields: dict[str, Any] = {"status": status, "error": error, "updated_at": timezone.now()}
    if envelope is not None:
        fields["envelope"] = envelope
        fields["result_id"] = envelope.get("result_id")
    updated = (
        NotebookNodeRun.objects.for_team(run.team_id)
        .filter(id=run.id, status=NotebookNodeRun.Status.RUNNING)
        .update(**fields)
    )
    # select_related: the recorder reads run.user and run.notebook; a plain refresh wipes
    # the FK caches and forces a lazy query per relation.
    run.refresh_from_db(from_queryset=NotebookNodeRun.objects.for_team(run.team_id).select_related("user", "notebook"))
    # Released whether or not this call won: the run is terminal either way, and giving a slot
    # back twice removes an absent set member, which does nothing. Holding it on the losing
    # path would keep a notebook blocked until the slot's TTL.
    release_run_slots(run.team_id, run.notebook.short_id, str(run.id))
    if updated:
        record_node_run_terminal(run, outcome or outcome_for_status(status))
    return bool(updated)


def touch_run_progress(team_id: int, notebook_short_id: str, run_id: str) -> None:
    """Record that the kernel is still working on `run_id`, resetting its watchdog clock.

    Called from the data plane, which is the kernel's only way back to PostHog during a run:
    every uncached HogQL input it materializes lands there. Without this the watchdog would
    measure total runtime from dispatch, and a cell with several inputs would outrun the
    budget while working correctly.

    Guarded on RUNNING so a late fetch cannot revive the clock of a run a callback or the
    watchdog already finished. Best effort: the run's progress matters less than the query
    the sandbox is waiting on, so a failure here must never fail the fetch.
    """
    # The same sign of life keeps the run's concurrency slots alive. Without it a long cell's
    # slot expires while it works, and the ceiling degrades from "ten at once" to "ten every
    # TTL" — a caller could hold an unbounded number by starting a batch each time one lapses.
    renew_run_slots(team_id, notebook_short_id, run_id)
    try:
        NotebookNodeRun.objects.for_team(team_id).filter(id=run_id, status=NotebookNodeRun.Status.RUNNING).update(
            updated_at=timezone.now()
        )
    except (DjangoValidationError, ValueError):
        # The id comes out of a signed token, so a malformed one means the minting side has a
        # bug. Swallow it here rather than failing the sandbox's fetch over it.
        logger.warning("notebook_run_progress_touch_invalid_run_id", run_id=run_id, team_id=team_id)


def record_kernel_read_scopes(team_id: int, run_id: str, read_scopes: set[str], runtime_id: str | None = None) -> bool:
    """Add what the data plane served `run_id` to its kernel's read scopes, before the rows leave.

    Not best effort: a lost write would let the kernel's later outputs reach readers denied these
    resources, so a failure fails the fetch. False when no kernel can be named, and the caller
    must then refuse the rows.
    """
    # The token names the kernel the run was dispatched to. The run's own field can already point at a
    # replacement kernel, which does not hold these rows.
    kernel_runtime_id = (
        UUID(runtime_id)
        if runtime_id
        else NotebookNodeRun.objects.for_team(team_id)
        .filter(id=run_id)
        .values_list("kernel_runtime_id", flat=True)
        .first()
    )
    if kernel_runtime_id is None:
        return False
    add_kernel_read_scopes(team_id, kernel_runtime_id, read_scopes)
    return True


def add_kernel_read_scopes(team_id: int, kernel_runtime_id: UUID, read_scopes: set[str]) -> None:
    with transaction.atomic():
        # nosemgrep: idor-lookup-without-user-and-team (internal data-plane path; a user filter would skip a kernel another user owns and lift its gate)
        runtime = KernelRuntime.objects.select_for_update().filter(id=kernel_runtime_id, team_id=team_id).first()
        # None is a kernel started before reads were recorded: its history stays unknown, and
        # kernel_read_scopes gates it on everything.
        if runtime is None or runtime.read_scopes is None or read_scopes.issubset(runtime.read_scopes):
            return
        runtime.read_scopes = sorted(read_scopes.union(runtime.read_scopes or []))
        runtime.save(update_fields=["read_scopes"])


def stored_credential_denied_scopes(scopes: list[str] | None) -> frozenset[str]:
    """What a run's credential may not read. A run stored before denials were recorded is denied every gated resource."""
    if scopes is None:
        return frozenset(access_controlled_posthog_tables().values())
    return frozenset(scopes)


def run_credential_denied_scopes(team_id: int, run_id: str | None) -> frozenset[str]:
    """What the credential that started `run_id` may not read, for the queries the sandbox makes without it.

    The dispatch snapshot is joined with the key's scopes as they are now, because a run and its data-plane
    token outlive the request by hours, and a key revoked or narrowed since then must not keep its authority.
    Raises `PermissionDenied` when the key, or the run's user, could no longer start the run at all, so the
    run reads nothing, ungated tables included.
    """
    if not run_id:
        return frozenset()
    # The same conditions authentication applies, so a key that would be refused now is missing here. A
    # rolled key's old secret is dead, so a roll after the run started counts as a revocation.
    key = (
        PersonalAPIKey.objects.filter(
            id=OuterRef("credential_personal_api_key_id"), user_id=OuterRef("user_id"), user__is_active=True
        )
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
        .filter(Q(last_rolled_at__isnull=True) | Q(last_rolled_at__lte=OuterRef("run_started_at")))
    )
    row = (
        NotebookNodeRun.objects.for_team(team_id)
        .filter(id=run_id, notebook__deleted=False)
        # A whole-notebook run's cells are created as it reaches them, after the request that holds the key.
        .annotate(run_started_at=Coalesce("notebook_run__created_at", "created_at"))
        .annotate(
            key_scopes=Subquery(key.values("scopes")[:1]),
            key_scoped_teams=Subquery(key.values("scoped_teams")[:1]),
            key_scoped_organizations=Subquery(key.values("scoped_organizations")[:1]),
        )
        .values_list(
            "credential_denied_scopes",
            "credential_personal_api_key_id",
            "user_id",
            "user__is_active",
            "user__email",
            "user__uuid",
            "team__organization__is_active",
            "team__organization__is_pending_deletion",
            "notebook_id",
            "notebook__created_by_id",
            "team__organization__enforce_verified_domains",
            "team__organization_id",
            "team__organization__members_can_use_personal_api_keys",
            "key_scopes",
            "key_scoped_teams",
            "key_scoped_organizations",
        )
        .first()
    )
    if row is None:
        raise PermissionDenied("The notebook run is no longer available.")
    (
        snapshot,
        key_id,
        user_id,
        user_is_active,
        user_email,
        user_uuid,
        organization_is_active,
        organization_pending_deletion,
        notebook_id,
        notebook_created_by_id,
        enforce_verified_domains,
        organization_id,
        members_can_use_keys,
        key_scopes,
        key_scoped_teams,
        key_scoped_organizations,
    ) = row
    if key_id is not None and (
        # `scopes` is never null on a stored key, so a null here means the key is gone or refused above.
        key_scopes is None
        or (bool(key_scoped_teams) and team_id not in key_scoped_teams)
        or (bool(key_scoped_organizations) and str(organization_id) not in key_scoped_organizations)
        or _key_lacks_run_scopes(key_scopes)
        or (not members_can_use_keys and _organization_bars_member_key(organization_id, user_id))
    ):
        raise PermissionDenied("The API key that started this run is no longer valid for it.")
    if organization_is_active is False or organization_pending_deletion:
        raise PermissionDenied("This run's organization is deactivated or pending deletion.")
    if user_id is not None and not user_is_active:
        raise PermissionDenied("The user who started this run is deactivated.")
    if user_id is not None and access_refused(
        SecuritySubject(email=user_email, user_uuid=str(user_uuid)), SecuritySurface.APP, call_site="notebook_run"
    ):
        raise PermissionDenied("The user who started this run is blocked.")
    if user_id is not None and not _user_may_run_queries(team_id, user_id, notebook_id, notebook_created_by_id):
        raise PermissionDenied("The user who started this run can no longer run queries in this notebook.")
    if (
        user_id is not None
        and enforce_verified_domains
        and _user_blocked_by_domain_enforcement(user_id, organization_id)
    ):
        raise PermissionDenied("The user who started this run is outside this organization's verified domains.")
    denied = set(stored_credential_denied_scopes(snapshot))
    if key_id is not None:
        denied |= credential_denied_read_scopes(key_scopes)
    return frozenset(denied)


def _user_may_run_queries(team_id: int, user_id: int, notebook_id: UUID, notebook_created_by_id: int | None) -> bool:
    """The project, query and notebook access the run endpoints require of the user, checked again for a running run."""
    subject = Subject(user_id=user_id)
    notebook = Resource(
        type=ResourceType.NOTEBOOK, id=str(notebook_id), project_id=team_id, created_by_id=notebook_created_by_id
    )
    return (
        authorization.check(resource=Resource.project(team_id), action=Action.VIEW, subject=subject)
        and authorization.check(
            resource=Resource(type=ResourceType.QUERY, project_id=team_id), action=Action.VIEW, subject=subject
        )
        and authorization.check(resource=notebook, action=Action.EDIT, subject=subject)
    )


def _user_blocked_by_domain_enforcement(user_id: int, organization_id: UUID) -> bool:
    user = User.objects.filter(id=user_id).first()
    organization = Organization.objects.filter(id=organization_id).first()
    if user is None or organization is None:
        return True
    return OrganizationDomain.objects.is_user_blocked_by_domain_enforcement(user, organization)


def _key_lacks_run_scopes(key_scopes: list[str]) -> bool:
    """Whether the key lost a scope the run endpoints require, so it could not start this run now."""
    held = translate_renamed_scopes(key_scopes)
    return "*" not in held and bool(scopes_not_covered(held, ["notebook:write", "query:read"]))


def _organization_bars_member_key(organization_id: UUID, user_id: int | None) -> bool:
    """`organization_refuses_human_member_api_key` without a request: the organization turned off personal API
    keys for members, and the key's owner is a human below admin."""
    organization = Organization.objects.get(id=organization_id)
    if not organization.is_feature_available(AvailableFeature.ORGANIZATION_SECURITY_SETTINGS):
        return False
    if User.objects.filter(id=user_id, type=UserType.SERVICE_ACCOUNT).exists():
        return False
    return (
        OrganizationMembership.objects.with_effective_level()
        .filter(organization_id=organization_id, user_id=user_id, resolved_level__lt=OrganizationMembership.Level.ADMIN)
        .exists()
    )


def running_kernel_read_scopes(notebook: Notebook, user: User | None) -> list[str]:
    """What the live kernel a request would reach has read, so a request that reads its namespace is held to it."""
    runtime = find_running_runtime(notebook, user)
    return kernel_read_scopes(notebook.team_id, runtime.id) if runtime else []


def kernel_read_scopes(team_id: int, kernel_runtime_id: UUID | None) -> list[str]:
    gated: list[str] = sorted(set(access_controlled_posthog_tables().values()))
    if kernel_runtime_id is None:
        # Only dispatch names the kernel, so a callback for a run without one has unknown provenance.
        return gated
    rows = list(
        # nosemgrep: idor-lookup-without-user-and-team (internal data-plane path; a user filter would skip a kernel another user owns and lift its gate)
        KernelRuntime.objects.filter(id=kernel_runtime_id, team_id=team_id).values_list("read_scopes", flat=True)[:1]
    )
    if not rows or rows[0] is None:
        # A kernel row that is gone, or that started before reads were recorded, may have held any gated rows.
        return gated
    return sorted(rows[0])


def seconds_until_kernel_run_is_stale(run: NotebookNodeRun) -> float | None:
    """How long a RUNNING kernel run has left before the watchdog may fail it, or None when it never will."""
    if run.node_type == NotebookNodeRun.NodeType.HOGQL or run.status != NotebookNodeRun.Status.RUNNING:
        return None
    return max(KERNEL_RUN_RESULT_GRACE_SECONDS - (timezone.now() - run.updated_at).total_seconds(), 0.0)


def expire_stale_kernel_run(run: NotebookNodeRun) -> bool:
    """Fail a kernel (python/duckdb) run whose callback never arrived; return whether it did.

    The sandbox POSTs its envelope exactly once, with no retry, so a lost delivery leaves
    the row RUNNING with nothing left to complete it. The dispatch workflow's mark-failed
    activity does not cover this: it fires when dispatch never landed, not when a run landed
    and then went quiet. This is the watchdog the kernel lane never had, mirroring
    `sync_direct_run`'s grace expiry for the lane that already has one.

    Anchored on `updated_at`, which dispatch writes when it records the kernel that took the
    run and `touch_run_progress` re-writes on every data-plane fetch, so the budget measures
    the gap since the kernel was last seen working rather than the run's total time.

    One gap stays uncovered: a run queued in the kernel behind another cell makes no fetches
    of its own, so its clock runs while it waits. That needs several runs dispatched to one
    kernel at once, which the editor never does (a chain waits for each cell), so it takes an
    API caller running cells in parallel.

    Safe to call from any reader: it is a no-op for a hogql run, for a run that already
    reached a terminal state, and for one still inside its budget.
    """
    if run.node_type == NotebookNodeRun.NodeType.HOGQL:
        return False
    if run.status != NotebookNodeRun.Status.RUNNING:
        return False
    if (timezone.now() - run.updated_at).total_seconds() <= KERNEL_RUN_RESULT_GRACE_SECONDS:
        return False
    return finish_node_run(
        run,
        NotebookNodeRun.Status.FAILED,
        error="The kernel never reported a result. Re-run the cell.",
        # A lost callback is a timeout, not a user error — the status alone would file it
        # under the same bucket as a failed query.
        outcome=OUTCOME_TIMED_OUT,
    )
