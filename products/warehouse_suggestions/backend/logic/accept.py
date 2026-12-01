from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import asdict, fields
from datetime import timedelta
from typing import TYPE_CHECKING
from uuid import UUID

from posthog.clickhouse.workload import Workload
from posthog.dataclasses import frozen
from posthog.models.activity_logging.activity_log import Trigger

from products.access_control.backend.facade.api import get_restricted_properties_with_group_type_index_for_team
from products.data_catalog.backend.facade.api import certifications_for_team, certify, deprecate, propose_certification
from products.data_catalog.backend.facade.enums import CertificationStatus
from products.data_modeling.backend.facade.api import (
    HasDependentsError,
    IncrementalConfig,
    IncrementalConfigRefusedError,
    MaterializationFailedError,
    MaterializationForbiddenError,
    MaterializationRefusedError,
    RowCountOutcome,
    SavedQueryNotFoundError,
    definition_database,
    delete_saved_query_by_id,
    dependent_saved_query_ids,
    disable_saved_query_materialization,
    enable_saved_query_materialization,
    get_saved_query_columns,
    get_saved_query_sql,
    get_saved_query_summary,
    propose_incremental_config,
    repeated_keys_are_event_duplicates,
    saved_query_definitions,
    saved_query_still_materializes,
)
from products.data_modeling.backend.facade.contracts import SavedQueryDefinition
from products.warehouse_sources.backend.facade.api import (
    direct_access_table_ids,
    get_queryable_table,
    saved_queries_feeding_consumers,
)

from ..facade.contracts import (
    AcceptFailedError,
    AcceptOptionRefusedError,
    AcceptOptions,
    CertificationAsset,
    CreatedAsset,
    DeletionAsset,
    DeprecatePayload,
    MaterializationAsset,
    MaterializePayload,
    SubjectAlreadyCertifiedError,
    SubjectEditAccessRequiredError,
    SuggestionAlreadyDecidedError,
    SuggestionOutdatedError,
    SuggestionPayload,
    SuggestionSubjectGoneError,
    UnmaterializationAsset,
    UnmaterializePayload,
)
from ..facade.enums import (
    WarehouseSuggestionKind,
    WarehouseSuggestionRefreshMode,
    WarehouseSuggestionStatus,
    WarehouseSuggestionSubjectKind,
)
from ..models import WarehouseSuggestion
from .analytics import SuggestionOutcome, report_outcomes
from .candidates.base import inlining_could_deny_a_reader, reads_direct_source
from .candidates.unmaterialize import effective_definition
from .payloads import payload_from_json
from .row_counts import count_and_remember_row_count, remembered_row_count
from .rules import RULES
from .suggestions import HUMAN_TRANSITIONS, DeprecateChoice, Transitions, deprecate_choice, transition_to

if TYPE_CHECKING:
    from posthog.models import Team, User

    from products.data_catalog.backend.facade.api import TableCertification
    from products.data_modeling.backend.facade.api import SavedQueryFrequencyBounds


@frozen
class AcceptRequest:
    team: "Team"
    user: "User"
    options: AcceptOptions
    was_impersonated: bool


class Acceptor(ABC):
    @property
    def option_fields(self) -> frozenset[str]:
        return frozenset()

    @abstractmethod
    def accept(
        self, suggestion: WarehouseSuggestion, payload: SuggestionPayload, request: AcceptRequest
    ) -> CreatedAsset: ...


KEEP_MATERIALIZED_FIELD = "keep_materialized"
DELETE_VIEW_FIELD = "delete_view"
MARK_DEPRECATED_FIELD = "mark_deprecated"
NOTHING_TO_STOP = (
    "mark_deprecated=false only stops a materialized view's refreshes. "
    "To leave the view as it is, dismiss the suggestion with not_now instead."
)
STOP_ONLY_CONFLICTS = "mark_deprecated=false cannot be combined with keep_materialized or delete_view."
DELETE_NEEDS_EVERY_DAY_OF_READS = (
    "Some days in the read window have no read data, so a view read only on those days would look unread. "
    "Mark it deprecated instead."
)
ALREADY_MARKED_DEPRECATED = (
    "This suggestion was already accepted by marking the view deprecated. Change the view from its page instead."
)
ACCEPTED_BY_ANOTHER_REQUEST = "Another request just accepted this suggestion. Reload it to see what changed."
ALREADY_DELETED = "This suggestion was already accepted by deleting the view."
ALREADY_STOPPED_REFRESHES = (
    "This suggestion was already accepted by stopping the view's refreshes without marking it deprecated. "
    "Change the view from its page instead."
)


ALREADY_ACCEPTED_AS: Mapping[DeprecateChoice, str] = {
    DeprecateChoice.MARK_DEPRECATED: ALREADY_MARKED_DEPRECATED,
    DeprecateChoice.ONLY_STOP_REFRESHES: ALREADY_STOPPED_REFRESHES,
    DeprecateChoice.DELETE: ALREADY_DELETED,
}
WAREHOUSE_SUGGESTION_TRIGGER_JOB_TYPE = "warehouse_suggestion"
OTHER_VIEWS_READ_IT = "Other views now read from this view."
SYNCS_READ_IT = "This view now feeds person properties, account properties, a destination or a workflow."
READS_DIRECT_SOURCE = "This view now reads a direct-connection source, whose reads are not logged."
READERS_WOULD_LOSE_ACCESS = (
    "Someone who can read this view may not be able to read the tables it reads from, "
    "so they could lose access once it computes on read."
)


@frozen
class CertificationAcceptor(Acceptor):
    status: CertificationStatus
    apply: "Callable[[TableCertification, User], TableCertification]"
    reuses_existing: bool
    stops_materialization: bool = False

    @property
    def option_fields(self) -> frozenset[str]:
        return frozenset({KEEP_MATERIALIZED_FIELD}) if self.stops_materialization else frozenset()

    def accept(
        self, suggestion: WarehouseSuggestion, payload: SuggestionPayload, request: AcceptRequest
    ) -> CreatedAsset:
        stops = self.stops_materialization and _may_stop_materializing(suggestion, request.options)
        if stops:
            stop_materializing(suggestion, request)
        certification = self._certification(suggestion, request)
        self.apply(certification, request.user)
        return CertificationAsset(certification_id=str(certification.id), stopped_materialization=stops)

    def _certification(self, suggestion: WarehouseSuggestion, request: AcceptRequest) -> "TableCertification":
        subject_kind = WarehouseSuggestionSubjectKind(suggestion.subject_kind)
        is_table = subject_kind == WarehouseSuggestionSubjectKind.TABLE
        table_id = suggestion.subject_id if is_table else None
        saved_query_id = None if is_table else suggestion.subject_id
        existing = (
            certifications_for_team(request.team).filter(table_id=table_id, saved_query_id=saved_query_id).first()
        )
        if existing is None:
            return propose_certification(
                team=request.team,
                user=request.user,
                table_id=table_id,
                saved_query_id=saved_query_id,
                proposed_status=self.status,
            )
        if not self.reuses_existing:
            raise SubjectAlreadyCertifiedError(subject_kind)
        return existing


class DeprecateAcceptor(CertificationAcceptor):
    @property
    def option_fields(self) -> frozenset[str]:
        return super().option_fields | {DELETE_VIEW_FIELD, MARK_DEPRECATED_FIELD}

    def accept(
        self, suggestion: WarehouseSuggestion, payload: SuggestionPayload, request: AcceptRequest
    ) -> CreatedAsset:
        if request.options.mark_deprecated is False:
            return _only_stop_materializing(suggestion, request)
        if not request.options.delete_view:
            return super().accept(suggestion, payload, request)
        if suggestion.evidence.get("days_with_data", 0) < RULES.window_days:
            raise AcceptOptionRefusedError(DELETE_VIEW_FIELD, DELETE_NEEDS_EVERY_DAY_OF_READS)
        blocker = _delete_blocker(suggestion.team_id, suggestion.subject_id)
        if blocker is not None:
            raise SuggestionOutdatedError(blocker)
        stopped_materialization = saved_query_still_materializes(suggestion.team_id, suggestion.subject_id)
        try:
            delete_saved_query_by_id(
                suggestion.team_id,
                suggestion.subject_id,
                user=request.user,
                was_impersonated=request.was_impersonated,
                trigger=suggestion_trigger(suggestion),
            )
        except SavedQueryNotFoundError:
            raise SuggestionSubjectGoneError(WarehouseSuggestionSubjectKind.SAVED_QUERY)
        except HasDependentsError:
            raise SuggestionOutdatedError(OTHER_VIEWS_READ_IT)
        return DeletionAsset(saved_query_id=str(suggestion.subject_id), stopped_materialization=stopped_materialization)


def _delete_blocker(team_id: int, saved_query_id: UUID) -> str | None:
    if dependent_saved_query_ids(team_id, [saved_query_id]).get(saved_query_id):
        return OTHER_VIEWS_READ_IT
    if saved_query_id in saved_queries_feeding_consumers(team_id, [saved_query_id]):
        return SYNCS_READ_IT
    if reads_direct_source(team_id, saved_query_id, direct_access_table_ids(team_id)):
        return READS_DIRECT_SOURCE
    return None


def _only_stop_materializing(suggestion: WarehouseSuggestion, request: AcceptRequest) -> UnmaterializationAsset:
    if request.options.keep_materialized or request.options.delete_view:
        raise AcceptOptionRefusedError(MARK_DEPRECATED_FIELD, STOP_ONLY_CONFLICTS)
    definition = _definition(suggestion)
    if definition is None:
        raise SuggestionSubjectGoneError(WarehouseSuggestionSubjectKind.SAVED_QUERY)
    if not saved_query_still_materializes(suggestion.team_id, definition.id):
        raise AcceptOptionRefusedError(MARK_DEPRECATED_FIELD, NOTHING_TO_STOP)
    blocker = stop_blocker(suggestion.team_id, definition)
    if blocker is not None:
        raise SuggestionOutdatedError(blocker)
    stop_materializing(suggestion, request)
    return UnmaterializationAsset(saved_query_id=str(suggestion.subject_id))


def _may_stop_materializing(suggestion: WarehouseSuggestion, options: AcceptOptions) -> bool:
    if suggestion.subject_kind != WarehouseSuggestionSubjectKind.SAVED_QUERY or options.keep_materialized:
        return False
    definition = _definition(suggestion)
    return (
        definition is not None
        and saved_query_still_materializes(suggestion.team_id, definition.id)
        and stop_blocker(suggestion.team_id, definition) is None
    )


def _definition(suggestion: WarehouseSuggestion) -> SavedQueryDefinition | None:
    return next(iter(saved_query_definitions(suggestion.team_id, ids=[suggestion.subject_id])), None)


def stop_blocker(team_id: int, definition: SavedQueryDefinition) -> str | None:
    if dependent_saved_query_ids(team_id, [definition.id]).get(definition.id):
        return OTHER_VIEWS_READ_IT
    if definition.id in saved_queries_feeding_consumers(team_id, [definition.id]):
        return SYNCS_READ_IT
    if reads_direct_source(team_id, definition.id, direct_access_table_ids(team_id)):
        return READS_DIRECT_SOURCE
    if inlining_could_deny_a_reader(team_id, definition.id):
        return READERS_WOULD_LOSE_ACCESS
    return None


def suggestion_trigger(suggestion: WarehouseSuggestion) -> Trigger:
    return Trigger(
        job_type=WAREHOUSE_SUGGESTION_TRIGGER_JOB_TYPE, job_id=str(suggestion.id), payload={"kind": suggestion.kind}
    )


def stop_materializing(suggestion: WarehouseSuggestion, request: AcceptRequest) -> None:
    try:
        disable_saved_query_materialization(
            suggestion.team_id,
            suggestion.subject_id,
            user=request.user,
            was_impersonated=request.was_impersonated,
            trigger=suggestion_trigger(suggestion),
        )
    except SavedQueryNotFoundError:
        raise SuggestionSubjectGoneError(WarehouseSuggestionSubjectKind.SAVED_QUERY)
    except MaterializationForbiddenError:
        raise SubjectEditAccessRequiredError(WarehouseSuggestionSubjectKind.SAVED_QUERY)
    except MaterializationRefusedError as error:
        raise AcceptOptionRefusedError(KEEP_MATERIALIZED_FIELD, str(error))
    except MaterializationFailedError as error:
        raise AcceptFailedError(str(error))


NO_LONGER_MATERIALIZED = "This view is no longer materialized."
NOW_REFRESHES_INCREMENTALLY = (
    "This view now refreshes incrementally, so the suggestion's cost estimate no longer applies."
)
NOW_CALLS_DECISION_FUNCTIONS = "This view now calls jev() or decide(), which would run a model on every read."
QUERY_CHANGED = (
    "This view's query, or the query of a view it reads from, changed after the suggestion was made, "
    "so its read time estimate no longer applies."
)


class UnmaterializeAcceptor(Acceptor):
    def accept(
        self, suggestion: WarehouseSuggestion, payload: SuggestionPayload, request: AcceptRequest
    ) -> CreatedAsset:
        definition = _definition(suggestion)
        if definition is None:
            raise SuggestionSubjectGoneError(WarehouseSuggestionSubjectKind.SAVED_QUERY)
        if (
            not isinstance(payload, UnmaterializePayload)
            or payload.query_fingerprint != effective_definition(suggestion.team_id, definition).fingerprint
        ):
            raise SuggestionOutdatedError(QUERY_CHANGED)
        blocker = _unmaterialize_blocker(suggestion.team_id, definition)
        if blocker is not None:
            raise SuggestionOutdatedError(blocker)
        stop_materializing(suggestion, request)
        return UnmaterializationAsset(saved_query_id=str(suggestion.subject_id))


def _unmaterialize_blocker(team_id: int, definition: SavedQueryDefinition) -> str | None:
    if not saved_query_still_materializes(team_id, definition.id):
        return NO_LONGER_MATERIALIZED
    if definition.refreshes_incrementally:
        return NOW_REFRESHES_INCREMENTALLY
    if definition.calls_decision_functions:
        return NOW_CALLS_DECISION_FUNCTIONS
    return stop_blocker(team_id, definition)


VIEW_CHANGED_SINCE_SUGGESTED = (
    "This view changed after the suggestion was made, so it can no longer refresh incrementally on the suggested keys."
)
TOO_MANY_ROWS_FOR_INCREMENTAL = (
    "This view now returns too many rows to refresh incrementally. Accept the suggestion with a full refresh instead."
)
ROW_COUNT_NOT_FINISHED = (
    "Couldn't check how many rows this view returns. Try again later, or accept the suggestion with a full refresh."
)
HIDDEN_DATA_BLOCKS_ROW_COUNT = (
    "Some data in this view is hidden from you, so its size can't be checked for an incremental refresh. "
    "Accept the suggestion with a full refresh, or ask an admin to accept it."
)
OPTION_NOT_APPLICABLE = "This option does not apply to a {kind} suggestion."
KEYS_NEED_INCREMENTAL = (
    "incremental_key, unique_key and lookback_seconds only apply to an incremental refresh. "
    "Set refresh_mode to incremental to use them."
)
KEYS_REQUIRED = (
    "An incremental refresh needs an incremental_key and a unique_key. Choose them with view-check-incremental."
)
REFRESH_INTERVAL_FIELD = "refresh_interval_seconds"
REFRESH_MODE_FIELD = "refresh_mode"
INCREMENTAL_KEY_FIELD = "incremental_key"
UNIQUE_KEY_FIELD = "unique_key"


class MaterializeAcceptor(Acceptor):
    @property
    def option_fields(self) -> frozenset[str]:
        return frozenset(field.name for field in fields(AcceptOptions)) - {
            KEEP_MATERIALIZED_FIELD,
            DELETE_VIEW_FIELD,
            MARK_DEPRECATED_FIELD,
        }

    def accept(
        self, suggestion: WarehouseSuggestion, payload: SuggestionPayload, request: AcceptRequest
    ) -> CreatedAsset:
        if not isinstance(payload, MaterializePayload):
            raise AcceptFailedError("This suggestion has no refresh interval to apply.")
        options = request.options
        interval = timedelta(seconds=options.refresh_interval_seconds or payload.refresh_interval_seconds)
        incremental_config = _incremental_config(payload, options)
        if incremental_config is not None and not _chose_keys(options):
            _check_the_suggested_keys(suggestion, incremental_config, request.user)
        try:
            enable_saved_query_materialization(
                suggestion.team_id,
                suggestion.subject_id,
                user=request.user,
                frequency_target=interval,
                visible_blocker_names=_no_blocker_names,
                was_impersonated=request.was_impersonated,
                incremental_config=incremental_config,
                trigger=suggestion_trigger(suggestion),
            )
        except SavedQueryNotFoundError:
            raise SuggestionSubjectGoneError(WarehouseSuggestionSubjectKind.SAVED_QUERY)
        except MaterializationForbiddenError:
            raise SubjectEditAccessRequiredError(WarehouseSuggestionSubjectKind.SAVED_QUERY)
        except IncrementalConfigRefusedError as error:
            raise _incremental_refusal(error, options)
        except MaterializationRefusedError as error:
            raise AcceptOptionRefusedError(REFRESH_INTERVAL_FIELD, str(error))
        except MaterializationFailedError as error:
            raise AcceptFailedError(str(error))
        return _materialization_asset(suggestion, interval, incremental_config)


def _incremental_config(payload: MaterializePayload, options: AcceptOptions) -> IncrementalConfig | None:
    if (options.refresh_mode or payload.refresh_mode) == WarehouseSuggestionRefreshMode.FULL:
        if _chose_keys(options) or options.lookback_seconds is not None:
            raise AcceptOptionRefusedError(REFRESH_MODE_FIELD, KEYS_NEED_INCREMENTAL)
        return None
    incremental_key = options.incremental_key or payload.incremental_key
    if incremental_key is None:
        raise AcceptOptionRefusedError(INCREMENTAL_KEY_FIELD, KEYS_REQUIRED)
    unique_key = options.unique_key or payload.unique_key
    if not unique_key:
        raise AcceptOptionRefusedError(UNIQUE_KEY_FIELD, KEYS_REQUIRED)
    return IncrementalConfig(
        incremental_key=incremental_key,
        unique_key=unique_key,
        lookback_seconds=payload.lookback_seconds if options.lookback_seconds is None else options.lookback_seconds,
    )


def _incremental_refusal(error: IncrementalConfigRefusedError, options: AcceptOptions) -> Exception:
    if not _chose_keys(options):
        return SuggestionOutdatedError(f"{VIEW_CHANGED_SINCE_SUGGESTED} {error}")
    refused_key = error.refused_keys[0] if error.refused_keys else INCREMENTAL_KEY_FIELD
    return AcceptOptionRefusedError(refused_key, str(error))


def _check_the_suggested_keys(suggestion: WarehouseSuggestion, config: IncrementalConfig, user: "User") -> None:
    sql = get_saved_query_sql(suggestion.team_id, suggestion.subject_id) or ""
    if not _still_proposed(suggestion, sql, config, user):
        raise SuggestionOutdatedError(VIEW_CHANGED_SINCE_SUGGESTED)
    if not repeated_keys_are_event_duplicates(sql, config.unique_key):
        return
    if get_restricted_properties_with_group_type_index_for_team(user=user, team_id=suggestion.team_id):
        raise AcceptOptionRefusedError(REFRESH_MODE_FIELD, HIDDEN_DATA_BLOCKS_ROW_COUNT)
    outcome = _current_row_count(suggestion, sql, user)
    if outcome == RowCountOutcome.TOO_MANY_ROWS:
        raise SuggestionOutdatedError(TOO_MANY_ROWS_FOR_INCREMENTAL)
    if outcome == RowCountOutcome.NOT_FINISHED:
        raise AcceptFailedError(ROW_COUNT_NOT_FINISHED)


def _current_row_count(suggestion: WarehouseSuggestion, sql: str, user: "User") -> RowCountOutcome:
    remembered = remembered_row_count(suggestion.team_id, suggestion.subject_id, sql)
    if remembered is not None and remembered != RowCountOutcome.FITS:
        return remembered
    return count_and_remember_row_count(
        suggestion.team_id, suggestion.subject_id, sql, RULES.materialize, workload=Workload.ONLINE, user=user
    )


def _still_proposed(suggestion: WarehouseSuggestion, sql: str, config: IncrementalConfig, user: "User") -> bool:
    proposed = propose_incremental_config(
        sql,
        get_saved_query_columns(suggestion.team_id, suggestion.subject_id),
        database=definition_database(suggestion.team_id, user=user),
    )
    return (
        proposed is not None
        and proposed.incremental_key == config.incremental_key
        and set(proposed.unique_key) == set(config.unique_key)
    )


def _chose_keys(options: AcceptOptions) -> bool:
    return options.incremental_key is not None or options.unique_key is not None


def _materialization_asset(
    suggestion: WarehouseSuggestion, interval: timedelta, incremental_config: IncrementalConfig | None
) -> MaterializationAsset:
    return MaterializationAsset(
        saved_query_id=str(suggestion.subject_id),
        refresh_interval_seconds=int(interval.total_seconds()),
        refresh_mode=WarehouseSuggestionRefreshMode.INCREMENTAL
        if incremental_config
        else WarehouseSuggestionRefreshMode.FULL,
        incremental_key=incremental_config.incremental_key if incremental_config else None,
        unique_key=incremental_config.unique_key if incremental_config else (),
        lookback_seconds=incremental_config.lookback_seconds if incremental_config else 0,
    )


def chosen_fields(options: AcceptOptions) -> tuple[str, ...]:
    return tuple(field.name for field in fields(options) if getattr(options, field.name) is not None)


def changed_fields(options: AcceptOptions, payload: SuggestionPayload) -> tuple[str, ...]:
    return tuple(name for name in chosen_fields(options) if getattr(payload, name, None) != getattr(options, name))


ACCEPTORS: Mapping[WarehouseSuggestionKind, Acceptor] = {
    WarehouseSuggestionKind.CERTIFY: CertificationAcceptor(
        status=CertificationStatus.CERTIFIED, apply=certify, reuses_existing=False
    ),
    WarehouseSuggestionKind.DEPRECATE: DeprecateAcceptor(
        status=CertificationStatus.DEPRECATED, apply=deprecate, reuses_existing=True, stops_materialization=True
    ),
    WarehouseSuggestionKind.MATERIALIZE: MaterializeAcceptor(),
    WarehouseSuggestionKind.UNMATERIALIZE: UnmaterializeAcceptor(),
}


RELEASE_TRANSITIONS: Transitions = {WarehouseSuggestionStatus.ACCEPTED: frozenset({WarehouseSuggestionStatus.PROPOSED})}


@frozen
class RefreshSavings:
    stopped_materialization: bool
    refresh_seconds_per_month: float
    refresh_bytes_per_month: float


NO_REFRESH_SAVINGS = RefreshSavings(
    stopped_materialization=False, refresh_seconds_per_month=0, refresh_bytes_per_month=0
)


@frozen
class AcceptOutcome:
    suggestion: WarehouseSuggestion
    newly_accepted: bool
    changed_fields: tuple[str, ...] = ()
    savings: RefreshSavings = NO_REFRESH_SAVINGS


def accept(team_id: int, suggestion_id: UUID, request: AcceptRequest) -> AcceptOutcome:
    try:
        return _accept(team_id, suggestion_id, request)
    except (SuggestionSubjectGoneError, SubjectAlreadyCertifiedError):
        resolved = _resolve_quietly(team_id, suggestion_id)
        if resolved is not None:
            report_outcomes(SuggestionOutcome.AUTO_RESOLVED, [resolved], team=request.team)
        raise


def _resolve_quietly(team_id: int, suggestion_id: UUID) -> WarehouseSuggestion | None:
    try:
        return transition_to(suggestion_id, team_id, WarehouseSuggestionStatus.AUTO_RESOLVED, user_id=None)
    except (SuggestionAlreadyDecidedError, WarehouseSuggestion.DoesNotExist):
        return None


def _accept(team_id: int, suggestion_id: UUID, request: AcceptRequest) -> AcceptOutcome:
    suggestion = WarehouseSuggestion.objects.for_team(team_id).get(id=suggestion_id)
    kind = WarehouseSuggestionKind(suggestion.kind)
    acceptor = ACCEPTORS[kind]
    _refuse_options_the_kind_ignores(acceptor, kind, request.options)
    status = WarehouseSuggestionStatus(suggestion.status)
    if status == WarehouseSuggestionStatus.ACCEPTED:
        _refuse_a_different_deprecate_choice(suggestion, request.options)
        return AcceptOutcome(suggestion=suggestion, newly_accepted=False)
    if status != WarehouseSuggestionStatus.PROPOSED:
        raise SuggestionAlreadyDecidedError(status, WarehouseSuggestionStatus.ACCEPTED)
    if not _subject_exists(suggestion):
        raise SuggestionSubjectGoneError(WarehouseSuggestionSubjectKind(suggestion.subject_kind))
    payload = payload_from_json(kind, suggestion.payload_version, suggestion.payload)
    try:
        claimed = transition_to(
            suggestion.id,
            team_id,
            WarehouseSuggestionStatus.ACCEPTED,
            user_id=request.user.id,
            transitions=HUMAN_TRANSITIONS,
        )
    except SuggestionAlreadyDecidedError:
        current = WarehouseSuggestion.objects.for_team(team_id).get(id=suggestion_id)
        if current.status != WarehouseSuggestionStatus.ACCEPTED:
            raise
        _refuse_a_different_deprecate_choice(current, request.options)
        return AcceptOutcome(suggestion=current, newly_accepted=False)
    try:
        created_asset = acceptor.accept(claimed, payload, request)
    except Exception:
        transition_to(
            suggestion.id, team_id, WarehouseSuggestionStatus.PROPOSED, user_id=None, transitions=RELEASE_TRANSITIONS
        )
        raise
    claimed.created_asset = asdict(created_asset)
    claimed.save(update_fields=["created_asset"])
    return AcceptOutcome(
        suggestion=claimed,
        newly_accepted=True,
        changed_fields=changed_fields(request.options, payload),
        savings=refresh_savings(created_asset, payload),
    )


def refresh_savings(created_asset: CreatedAsset, payload: SuggestionPayload) -> RefreshSavings:
    if not _stopped_materialization(created_asset) or not isinstance(payload, DeprecatePayload | UnmaterializePayload):
        return NO_REFRESH_SAVINGS
    return RefreshSavings(
        stopped_materialization=True,
        refresh_seconds_per_month=payload.refresh_seconds_per_month,
        refresh_bytes_per_month=payload.refresh_bytes_per_month,
    )


def _stopped_materialization(created_asset: CreatedAsset) -> bool:
    if isinstance(created_asset, UnmaterializationAsset):
        return True
    return isinstance(created_asset, CertificationAsset | DeletionAsset) and created_asset.stopped_materialization


def _refuse_options_the_kind_ignores(acceptor: Acceptor, kind: WarehouseSuggestionKind, options: AcceptOptions) -> None:
    ignored = [name for name in chosen_fields(options) if name not in acceptor.option_fields]
    if ignored:
        raise AcceptOptionRefusedError(ignored[0], OPTION_NOT_APPLICABLE.format(kind=kind))


def _refuse_a_different_deprecate_choice(suggestion: WarehouseSuggestion, options: AcceptOptions) -> None:
    if suggestion.kind != WarehouseSuggestionKind.DEPRECATE:
        return
    if suggestion.created_asset is None:
        raise SuggestionOutdatedError(ACCEPTED_BY_ANOTHER_REQUEST)
    accepted_choice = deprecate_choice(suggestion.kind, suggestion.created_asset)
    if accepted_choice is not None and accepted_choice != _requested_deprecate_choice(options):
        raise SuggestionOutdatedError(ALREADY_ACCEPTED_AS[accepted_choice])


def _requested_deprecate_choice(options: AcceptOptions) -> DeprecateChoice:
    if options.delete_view:
        return DeprecateChoice.DELETE
    if options.mark_deprecated is False:
        return DeprecateChoice.ONLY_STOP_REFRESHES
    return DeprecateChoice.MARK_DEPRECATED


def _subject_exists(suggestion: WarehouseSuggestion) -> bool:
    if suggestion.subject_kind == WarehouseSuggestionSubjectKind.TABLE:
        return get_queryable_table(suggestion.subject_id, suggestion.team_id) is not None
    return get_saved_query_summary(suggestion.team_id, suggestion.subject_id) is not None


def _no_blocker_names(bounds: "SavedQueryFrequencyBounds") -> dict[str, str]:
    return {}
