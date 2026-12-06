"""Scanner-level RBAC helper shared by the alert engine (run-time creator gate) and the
API serializer (write-time editor gate). Lives outside `temporal/` so the API can import it without
pulling the temporal package onto its import path.

Also home to the two queries that read observations back across scanner origins, so `all_origins`
appears once instead of at every reading call site."""

import uuid
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, Literal

from django.db.models import Q

from rest_framework.exceptions import NotFound, PermissionDenied

from posthog.models.organization import OrganizationMembership
from posthog.models.team import Team
from posthog.models.user import User
from posthog.permissions import request_subject

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.authorization.backend.presentation.querysets import filter_queryset
from products.authorization.backend.presentation.resources import resource_for_object
from products.replay_vision.backend.models.replay_scanner import ReplayScanner, ScannerDisabledReason
from products.replay_vision.backend.scope.load import EXPERIMENT_ID_SNAPSHOT_STORES, experiment_id_of

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from products.replay_vision.backend.models.replay_observation import ReplayObservation


def is_uuid(value: str) -> bool:
    try:
        uuid.UUID(str(value))
    except (ValueError, TypeError):
        return False
    return True


# Error code clients key on to offer taking over a scanner whose creator lost recording access.
SCANNER_CREATOR_LOST_ACCESS_CODE = "scanner_creator_lost_access"


def recording_viewer_access(user: User | None, team: Team) -> UserAccessControl | None:
    """The user's access in the project, when they are active, a member and can view its recordings."""
    if user is None or not user.is_active:
        return None
    if not OrganizationMembership.objects.filter(user=user, organization_id=team.organization_id).exists():
        return None
    access = UserAccessControl(user=user, team=team, organization_id=str(team.organization_id))
    if not access.has_project_access:
        return None
    authorization.reuse_current_rules(access)
    if not authorization.check(
        resource=Resource(type=ResourceType.SESSION_RECORDING, project_id=team.id),
        action=Action.VIEW,
        subject=Subject(user_id=user.pk),
    ):
        return None
    return access


def creator_can_scan(scanner: ReplayScanner) -> bool:
    """Whether the sweep, which reads recordings as the scanner's creator, can still read them."""
    return scanner.created_by is None or recording_viewer_access(scanner.created_by, scanner.team) is not None


def unrunnable_reason(scanner: ReplayScanner) -> ScannerDisabledReason | None:
    """Why the sweep can never spend for this scanner, or None when it can."""
    if not scanner.team.organization.is_ai_data_processing_approved:
        return ScannerDisabledReason.NO_AI_CONSENT
    if not creator_can_scan(scanner):
        return ScannerDisabledReason.CREATOR_LOST_ACCESS
    return None


def scanners_for_reading_observations(team_id: int) -> "QuerySet[ReplayScanner]":
    """Every scanner whose observations can be read, inline scans included.

    The one place `all_origins` belongs on a read path. `ReplayScanner.objects` is configured-only so
    that a new call site can't leak inline scans into a list or a sweep, which leaves exactly one way to
    get this wrong: a path that reads results and forgets to opt back in, silently hiding an inline
    scan's answers. Go through this instead of naming the manager, and still apply the caller's own
    access-level filter on top — this widens origin, not RBAC.
    """
    return ReplayScanner.all_origins.filter(team_id=team_id)


def accessible_experiment_ids(
    access: UserAccessControl | None, team_id: int, experiment_ids: set[int] | None
) -> set[int]:
    """The experiments the caller may view, through the experiments facade. Empty input, empty result."""
    # Deferred: the experiments replay facade pulls in the recordings query modules, which circle
    # back into this package's importers.
    from products.experiments.backend.facade.replay import (  # noqa: PLC0415
        accessible_experiment_ids as facade_accessible_experiment_ids,
    )

    return facade_accessible_experiment_ids(access, team_id, experiment_ids=experiment_ids)


def readable_experiment_ids(access: UserAccessControl, team_id: int) -> set[int]:
    """Every experiment the caller may view in the team, the set `accessible_observations` gates rows on."""
    return accessible_experiment_ids(access, team_id, None)


def is_experiment_accessible(access: UserAccessControl | None, team_id: int, experiment_id: int) -> bool:
    """Whether the caller may view this experiment, filtered by object-level access (not just team).

    The single source of truth for "is a scanner-viewer allowed to know this experiment exists".
    A denied or cross-team id reads as inaccessible, so callers can treat it as not-found rather
    than disclosing the experiment through a scanner surface. `access` is None only outside request
    context (internal serialization), where there is no viewer to gate on, so it passes.
    """
    return experiment_id in accessible_experiment_ids(access, team_id, {experiment_id})


def scanner_experiment_scope_q(*, unrestricted: bool = False, experiment_ids: Iterable[int] = ()) -> Q:
    """Scanner rows whose experiment scope matches: watching no experiment (`unrestricted`) and/or
    watching one of `experiment_ids`, OR-combined.

    Reads all three stores: the `scope` column, the experiment scanner type's `scanner_config`,
    and the legacy `experiment_targeting` column the other types use (see `scope.load.stored_scope`
    for the same order on a single row).
    Phrased positively with `isnull` because on a nullable JSON path `.exclude` negates to NULL and
    wrongly drops unscoped rows. The lookup keys are written as literals (not composed from a
    variable) so the ORM-field-injection lint sees they're not caller input.
    """
    q = Q()
    if unrestricted:
        q |= Q(
            experiment_targeting__experiment_id__isnull=True,
            scanner_config__experiment_id__isnull=True,
            scope__experiment_id__isnull=True,
        )
    ids = list(experiment_ids)
    if ids:
        # `scope__experiment_id__in` is the lookup the partial expression index serves.
        q |= (
            Q(scope__experiment_id__in=ids)
            | Q(experiment_targeting__experiment_id__in=ids)
            | Q(scanner_config__experiment_id__in=ids)
        )
    return q


_OBSERVATION_PREFIXES = ("", "observation__")


def snapshot_experiment_scope_q(
    *, unrestricted: bool = False, experiment_ids: Iterable[int] = (), prefix: Literal["", "observation__"] = ""
) -> Q:
    """`scanner_experiment_scope_q` for observation rows, over the frozen `scanner_snapshot`. `prefix` reaches the
    observation through a relation, such as `observation__` from a label."""
    if prefix not in _OBSERVATION_PREFIXES:
        raise ValueError(f"unsupported observation prefix {prefix!r}")
    # Built from the shared store list, so a store added later reaches this gate without an edit.
    # Leaving one out would read a snapshot held only in that store as naming no experiment, and
    # the `unrestricted` branch would hand its rows to a caller denied that experiment.
    paths = [f"{prefix}scanner_snapshot__{store}__experiment_id" for store in EXPERIMENT_ID_SNAPSHOT_STORES]
    q = Q()
    if unrestricted:
        # nosemgrep: orm-field-injection (every path is built from fixed strings; prefix is allowlisted above)
        q |= Q(**{f"{path}__isnull": True for path in paths})
    ids = list(experiment_ids)
    if ids:
        # Every store that names an experiment must name an accessible one. The stores can disagree
        # while a row still carries a scope the mirror has not caught up with, and an OR would let
        # the readable store of such a row unlock what the others restrict.
        # nosemgrep: orm-field-injection (every path is built from fixed strings; prefix is allowlisted above)
        named = Q()
        for path in paths:
            # nosemgrep: orm-field-injection (every path is built from fixed strings; prefix is allowlisted above)
            named |= Q(**{f"{path}__in": ids})
        for path in paths:
            # nosemgrep: orm-field-injection (every path is built from fixed strings; prefix is allowlisted above)
            named &= Q(**{f"{path}__isnull": True}) | Q(**{f"{path}__in": ids})
        q |= named
    return q


def accessible_observations(
    access: UserAccessControl, team_id: int, observations: "QuerySet[ReplayObservation]"
) -> "QuerySet[ReplayObservation]":
    """Drop observations whose recorded experiment the caller can't view.

    An observation's population is fixed at creation, so it authorizes against the experiment in its
    own `scanner_snapshot`, not the scanner's *current* targeting — retargeting or clearing a scanner
    must not expose the historical rows it produced under a restricted experiment. A snapshot with no
    experiment targeting (every observation predating this feature) is unrestricted here and stays
    subject to the scanner and session-recording gates the caller already passed.

    The accessible set comes from the team's experiments, which are few and indexed. The snapshot
    path has no index, so reading the ids off the observations instead scans the whole scanner or team.
    """
    accessible = accessible_experiment_ids(access, team_id, None)
    # Keep rows whose snapshot names no experiment (untargeted, unrestricted) OR an accessible one,
    # whichever snapshot store names it.
    return observations.filter(snapshot_experiment_scope_q(unrestricted=True, experiment_ids=accessible))


def can_read_observation(access: UserAccessControl, team_id: int, observation: "ReplayObservation") -> bool:
    """`accessible_observations` for one loaded row, read off its snapshot: no query for an untargeted scan,
    and one targeted lookup otherwise, instead of every accessible experiment in the project."""
    snapshot = observation.scanner_snapshot or {}
    experiment_ids = {
        experiment_id
        for store in EXPERIMENT_ID_SNAPSHOT_STORES
        if (experiment_id := (snapshot.get(store) or {}).get("experiment_id")) is not None
    }
    # Every named experiment must be accessible, for the reason in `snapshot_experiment_scope_q`.
    return not experiment_ids or accessible_experiment_ids(access, team_id, experiment_ids) >= experiment_ids


def readable_observation_scanner_ids(access: UserAccessControl, team_id: int) -> list[uuid.UUID]:
    """Scanner ids whose observations the caller may read across scanners, experiment access included.

    For the surfaces that scope by scanner (the session dock, Max search) rather than filter rows. A
    scanner is included when the caller can read the scanner (recording RBAC) and can view its current
    targeted experiment, if any. Batches the experiment lookup into one query instead of one per
    scanner. Row-level history is still gated by `accessible_observations` on the rows themselves; this
    only narrows which scanners are in scope.
    """
    scanners = list(
        filter_queryset(
            scanners_for_reading_observations(team_id),
            resource=Resource(type=ResourceType.REPLAY_SCANNER, project_id=team_id),
            subject=Subject(user_id=access.user.pk) if isinstance(access.user, User) else None,
        ).only("id", "scanner_type", "scanner_config", "experiment_targeting", "scope")
    )
    targeted = {eid for s in scanners if (eid := experiment_id_of(s)) is not None}
    accessible = accessible_experiment_ids(access, team_id, targeted)
    return [s.id for s in scanners if (eid := experiment_id_of(s)) is None or eid in accessible]


def can_read_targeted_experiment(access: UserAccessControl, team_id: int, scanner: ReplayScanner) -> bool:
    """Whether the caller may read a scanner given its *current* targeted experiment.

    Gates the per-scanner observation endpoint at the scanner level, so a denied experiment scanner
    reads as not-found. Row-level history within an accessible scanner is gated separately by
    `accessible_observations`, which follows each row's snapshot. A scanner with no targeting passes.
    """
    experiment_id = experiment_id_of(scanner)
    if experiment_id is None:
        return True
    return is_experiment_accessible(access, team_id, experiment_id)


def scanner_for_reading_observations(team_id: int, scanner_id: "str | uuid.UUID") -> ReplayScanner | None:
    """Resolve one scanner by id for reading its observations. See `scanners_for_reading_observations`."""
    if not is_uuid(str(scanner_id)):
        return None
    return scanners_for_reading_observations(team_id).filter(id=scanner_id).first()


def readable_scanner_ids(user: "User", team: Team, scanner_ids: list[str]) -> list[str]:
    """Restrict an action's bound scanner ids to the ones the given user may actually read.

    A vision action's scanner binding is user-supplied, so without this a user could point an action
    at a same-team scanner they lack `replay_scanner` viewer access to and receive its recording-derived
    reasoning and outcome in the synthesized report. The engine applies it to the action's creator on
    every run; the serializer applies it to the requesting user whenever the targeting changes. Mirrors
    the scanner-access gate `max_tools` applies on interactive reads (object-level access control; note
    the underlying queryset filter is a no-op for orgs without the access-control feature, where no
    per-scanner restriction exists anyway).
    """
    # Drop non-UUID ids before querying: `selection.scanner_ids` is a user-supplied CharField list, and a
    # malformed value would raise ValidationError inside the Temporal activity on every run (a permanent
    # retry loop). Mirrors the UUID pre-validation in `max_tools._resolve_scanner_scope`.
    valid_ids = [scanner_id for scanner_id in scanner_ids if is_uuid(scanner_id)]
    if not valid_ids:
        return []
    readable = filter_queryset(
        ReplayScanner.objects.filter(team_id=team.id, id__in=valid_ids),
        resource=Resource(type=ResourceType.REPLAY_SCANNER, project_id=team.id),
        subject=Subject(user_id=user.pk),
    )
    return [str(scanner_id) for scanner_id in readable.values_list("id", flat=True)]


def scanner_for_recording_derived_read(
    viewset: Any, scanner_id_kwarg: str = "parent_lookup_scanner_id"
) -> ReplayScanner:
    """The scanner named in a nested route's URL, once the caller may read what it produced.

    Observations and the scout reports written from them are both recording-derived, so both inherit
    the scanner's own RBAC *and* require session_recording read. Shared so that bar has one
    definition: a viewset that gates on only half of it leaks recording content.
    """
    try:
        scanner_id = uuid.UUID(viewset.kwargs[scanner_id_kwarg])
    except (KeyError, ValueError):
        raise NotFound()
    scanner = scanner_for_reading_observations(viewset.team_id, scanner_id)
    if scanner is None:
        raise NotFound()
    viewset.check_object_permissions(viewset.request, scanner)
    if not authorization.check(
        resource=Resource(type=ResourceType.SESSION_RECORDING, project_id=viewset.team_id),
        action=Action.VIEW,
        subject=request_subject(viewset.request),
    ):
        raise PermissionDenied("Reading replay observations requires session_recording read access.")
    # An experiment scanner's output is that experiment's exposed sessions, so reading it needs
    # experiment access too. Not-found, not 403: a denied experiment scanner reads as if it doesn't
    # exist, matching the serializer's targeting redaction.
    if not can_read_targeted_experiment(viewset.user_access_control, viewset.team_id, scanner):
        raise NotFound()
    return scanner


def readable_scanner_ids_in_scope(access: UserAccessControl, team_id: int, scanner_id: uuid.UUID | None) -> list[str]:
    """The one scanner asked for, or every scanner the caller may read observations of."""
    # Observations expose recording-derived output, so reading them across scanners requires session_recording read.
    if not authorization.check(
        resource=Resource(type=ResourceType.SESSION_RECORDING, project_id=team_id),
        action=Action.VIEW,
        subject=Subject(user_id=access.user.pk) if isinstance(access.user, User) else None,
    ):
        raise PermissionDenied("Reading replay observations requires session_recording read access.")
    if scanner_id is not None:
        scanner = scanner_for_reading_observations(team_id, scanner_id)
        # Not-found doubles as no-access so the response never leaks the scanner or its experiment.
        if (
            scanner is None
            or not authorization.check(
                resource=resource_for_object(scanner, team=access.team),
                action=Action.VIEW,
                subject=Subject(user_id=access.user.pk) if isinstance(access.user, User) else None,
            )
            or not can_read_targeted_experiment(access, team_id, scanner)
        ):
            raise NotFound("Scanner not found.")
        return [str(scanner.id)]
    return [str(sid) for sid in readable_observation_scanner_ids(access, team_id)]
