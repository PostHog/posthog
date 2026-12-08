from typing import Any

from django.db import transaction
from django.db.models import Count

import structlog
from drf_spectacular.utils import OpenApiResponse, extend_schema_serializer
from rest_framework import request, response, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework_dataclasses.serializers import DataclassSerializer

from posthog.api.mixins import validated_request
from posthog.helpers.impersonation import is_impersonated
from posthog.models.team import Team
from posthog.models.team.extensions import get_or_create_team_extension
from posthog.permissions import IsStaffUser

from products.feature_flags.backend.api.staff_cache import _team_ids_field
from products.feature_flags.backend.facade.enums import FlagEvaluationsMode
from products.feature_flags.backend.facade.flags import (
    FlagEvaluationsConfig,
    get_organization_flag_evaluations_config,
    get_organization_flag_evaluations_configs,
)
from products.feature_flags.backend.flag_evaluations_mode import (
    FLAG_EVALUATIONS_MODES_HELP,
    OrganizationModeChange,
    UnknownIdsError,
    get_organizations_of_teams,
    set_organizations_flag_evaluations_mode,
)
from products.feature_flags.backend.flag_limits import (
    archived_flags,
    flags_counted_toward_limit,
    get_max_archived_feature_flags_override_for_team,
    get_max_feature_flags_override_for_team,
    resolve_max_archived_feature_flags,
    resolve_max_feature_flags,
)
from products.feature_flags.backend.models.team_feature_flags_config import (
    CACHED_SETTING_DEFAULTS,
    MAX_ARCHIVED_FEATURE_FLAGS_OVERRIDE_CEILING,
    MAX_FEATURE_FLAGS_OVERRIDE_CEILING,
    PropertyMatchingVersion,
    TeamFeatureFlagsConfig,
)

logger = structlog.get_logger(__name__)

# A starting bound, not load-tested. Kept distinct from staff_cache.py's MAX_TEAMS_PER_MUTATION:
# this caps a batch read, that caps a bulk mutation fan-out, and the two happen to share a
# value today by coincidence, not by requirement.
MAX_TEAM_IDS_PER_QUERY = 50

# Caps the team ids of one flag_evaluations_mode write, which bounds the organizations that one
# transaction writes. Each team id adds at most one organization.
MAX_IDS_PER_MODE_WRITE = 50

MUTABLE_SETTINGS = (
    "minimal_flag_called_events",
    "property_matching_version",
    "null_counts_as_not_set",
    "max_feature_flags_override",
    "max_archived_feature_flags_override",
)

# Capacity overrides apply to the whole project, so they are read and written on the project root.
PROJECT_SCOPED_SETTINGS = {"max_feature_flags_override", "max_archived_feature_flags_override"}


def _config_row(
    *,
    team_id: int,
    minimal_flag_called_events: bool,
    property_matching_version: int,
    null_counts_as_not_set: bool,
    max_feature_flags_override: int | None,
    max_archived_feature_flags_override: int | None,
    flag_evaluations_config: FlagEvaluationsConfig,
    feature_flag_count: int,
    archived_feature_flag_count: int,
) -> dict[str, Any]:
    """Build the row shape shared by list() and set(), which both feed the same staff tools table."""
    return {
        "team_id": team_id,
        "minimal_flag_called_events": minimal_flag_called_events,
        "property_matching_version": property_matching_version,
        "null_counts_as_not_set": null_counts_as_not_set,
        "max_feature_flags_override": max_feature_flags_override,
        "effective_max_feature_flags": resolve_max_feature_flags(max_feature_flags_override),
        "max_archived_feature_flags_override": max_archived_feature_flags_override,
        "effective_max_archived_feature_flags": resolve_max_archived_feature_flags(max_archived_feature_flags_override),
        "flag_evaluations_mode": flag_evaluations_config.mode,
        "keep_writing_flag_calls_to_events": flag_evaluations_config.keeps_events_writes,
        "feature_flag_count": feature_flag_count,
        "archived_feature_flag_count": archived_feature_flag_count,
    }


class StaffTeamConfigQuerySerializer(serializers.Serializer):
    team_ids = _team_ids_field(
        f"Team ids to report feature-flags team config for (max {MAX_TEAM_IDS_PER_QUERY} per request). "
        "Repeat the param (?team_ids=1&team_ids=2) or pass one comma-separated value (?team_ids=1,2).",
        max_length=MAX_TEAM_IDS_PER_QUERY,
    )


class StaffTeamConfigSerializer(serializers.Serializer):
    team_id = serializers.IntegerField(help_text="Team id.")
    minimal_flag_called_events = serializers.BooleanField(
        help_text=(
            "Whether this team's SDKs receive the slim $feature_flag_called event shape "
            "(omitting fields only needed for experiments) instead of the full legacy shape."
        )
    )
    property_matching_version = serializers.ChoiceField(
        choices=PropertyMatchingVersion.choices,
        help_text="Property matching semantics used by /flags, local evaluation, and cohort generation.",
    )
    null_counts_as_not_set = serializers.BooleanField(
        help_text=(
            "Whether a property whose value is null counts as not set for the is_set and is_not_set "
            "operators, as it does in insights and cohorts. False means a null value counts as set."
        )
    )
    max_feature_flags_override = serializers.IntegerField(
        allow_null=True,
        help_text=(
            "Per-team override for the maximum number of feature flags this team may create, "
            "or null when the team uses the global default."
        ),
    )
    effective_max_feature_flags = serializers.IntegerField(
        help_text=(
            "The flag-count limit actually enforced for this team: the override when one is set, "
            "otherwise the global MAX_FEATURE_FLAGS_PER_TEAM setting."
        )
    )
    max_archived_feature_flags_override = serializers.IntegerField(
        allow_null=True,
        help_text=(
            "Per-team override for the maximum number of archived feature flags this team may keep, "
            "or null when the team uses the global default."
        ),
    )
    effective_max_archived_feature_flags = serializers.IntegerField(
        help_text=(
            "The archived-flag limit actually enforced for this team: the override when one is set, "
            "otherwise the global MAX_ARCHIVED_FEATURE_FLAGS_PER_TEAM setting."
        )
    )
    flag_evaluations_mode = serializers.ChoiceField(
        choices=FlagEvaluationsMode.choices,
        help_text=(
            "Which table the $feature_flag_called data of this team's organization is read from. Every team of "
            f"an organization shares one mode. {FLAG_EVALUATIONS_MODES_HELP} This is the stored mode: while the "
            "FLAG_EVALUATIONS_READS_FORCE_EVENTS instance setting is on, an organization on 1, or on 2 with its events writes kept, reads events anyway. "
            "An organization on 0 or 1 whose every team reads the native JSON events table reads as 2 with its events writes kept, "
            "so that setting moves it back to events as well."
        ),
    )
    keep_writing_flag_calls_to_events = serializers.BooleanField(
        help_text=(
            "Whether ingestion keeps writing $feature_flag_called to the events table for the organization of this "
            "team while it is on mode 2. Always false on modes 0 and 1."
        )
    )
    feature_flag_count = serializers.IntegerField(
        help_text=(
            "Number of feature flags that count toward the team's flag limit: flags that are neither "
            "deleted nor archived. The limit is enforced against this same count."
        )
    )
    archived_feature_flag_count = serializers.IntegerField(
        help_text=(
            "Number of archived feature flags that are not deleted. The archived-flag limit is enforced "
            "against this same count."
        )
    )


@extend_schema_serializer(many=False)
class StaffTeamConfigListResponseSerializer(serializers.Serializer):
    results = StaffTeamConfigSerializer(many=True, help_text="Per-team feature-flags config.")


class StaffTeamConfigMutationSerializer(serializers.Serializer):
    team_id = serializers.IntegerField(help_text="Team id to update. Exactly one team per request.")
    minimal_flag_called_events = serializers.BooleanField(
        required=False,
        help_text=(
            "New value for the team's minimal_flag_called_events setting. Omit to leave it "
            "unchanged. Only set true after confirming that team's SDK versions support the slim "
            "$feature_flag_called event shape."
        ),
    )
    property_matching_version = serializers.ChoiceField(
        choices=PropertyMatchingVersion.choices,
        required=False,
        help_text=(
            "New property matching version for the team. Version 1 preserves legacy behavior. "
            "Version 2 uses explicit scalar and array equality. Only set version 2 after confirming "
            "that the team's local-evaluation SDK versions support it. Omit to leave it unchanged."
        ),
    )
    null_counts_as_not_set = serializers.BooleanField(
        required=False,
        help_text=(
            "New value for the team's null_counts_as_not_set setting. True makes a property whose "
            "value is null count as not set for is_set and is_not_set, which changes the results of "
            "flags that use those operators on null values. Omit to leave it unchanged."
        ),
    )
    max_feature_flags_override = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=1,
        max_value=MAX_FEATURE_FLAGS_OVERRIDE_CEILING,
        help_text=(
            f"New per-team flag-count limit (1-{MAX_FEATURE_FLAGS_OVERRIDE_CEILING:,}). Send null "
            "to clear the override so the team falls back to the global default. Omit to leave it "
            "unchanged."
        ),
    )
    max_archived_feature_flags_override = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=1,
        max_value=MAX_ARCHIVED_FEATURE_FLAGS_OVERRIDE_CEILING,
        help_text=(
            f"New per-team archived-flag limit (1-{MAX_ARCHIVED_FEATURE_FLAGS_OVERRIDE_CEILING:,}). Send "
            "null to clear the override so the team falls back to the global default. Omit to leave it "
            "unchanged."
        ),
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if not attrs.keys() & MUTABLE_SETTINGS:
            raise serializers.ValidationError("Provide at least one setting to update.")
        return attrs


class StaffFlagEvaluationsModeMutationSerializer(serializers.Serializer):
    flag_evaluations_mode = serializers.ChoiceField(
        choices=FlagEvaluationsMode.choices,
        help_text=f"Target flag_evaluations mode. {FLAG_EVALUATIONS_MODES_HELP}",
    )
    team_ids = serializers.ListField(
        child=serializers.IntegerField(),
        min_length=1,
        max_length=MAX_IDS_PER_MODE_WRITE,
        help_text=(
            f"Teams whose organizations to move (max {MAX_IDS_PER_MODE_WRITE}). The mode belongs to the "
            "organization, so the write moves every team of each organization that owns one of these teams."
        ),
    )
    allow_downgrade = serializers.BooleanField(
        default=False,
        help_text=(
            "Also lower organizations that are above the target mode. Lowering an organization from 2 restarts "
            "the events writes that ingestion stopped for its teams. The events table keeps a gap for those teams "
            "for the time the organization spent on 2."
        ),
    )
    keep_writing_flag_calls_to_events = serializers.BooleanField(
        default=False,
        help_text=(
            "Only for mode 2. Ingestion keeps writing $feature_flag_called to the events table, while every reader "
            "behaves as on mode 2. The events copy starts when this takes effect and holds no earlier calls, so a "
            "read that moves back to events misses the calls only flag_evaluations holds. Any other mode clears it."
        ),
    )
    dry_run = serializers.BooleanField(
        default=False,
        help_text="Report what the write would change, and write nothing.",
    )


@extend_schema_serializer(component_name="StaffOrganizationModeChange")
class StaffOrganizationModeChangeSerializer(DataclassSerializer):
    current_mode = serializers.ChoiceField(
        choices=FlagEvaluationsMode.choices, help_text="The organization's mode before the write."
    )
    target_mode = serializers.ChoiceField(choices=FlagEvaluationsMode.choices, help_text="The target mode.")

    class Meta:
        dataclass = OrganizationModeChange
        exclude = ["organization_created_at"]
        extra_kwargs = {
            "organization_id": {"help_text": "Organization id."},
            "organization_name": {"help_text": "Organization name."},
            "team_count": {"help_text": "Teams of the organization. They all read the organization's mode."},
            "running_experiments_needing_flag_calls_in_events": {
                "help_text": "Running experiments of the organization that read $feature_flag_called from events without its $experiment_exposure copy: through an exposure action, an activation, or a metric. Mode 2 stops those events writes unless they are kept, and either way the events copy lacks the calls from before the writes stopped or were kept."
            },
            "current_keeps_events_writes": {
                "help_text": "True when ingestion kept writing $feature_flag_called to events for the organization before the write."
            },
            "target_keeps_events_writes": {
                "help_text": "True when ingestion keeps writing $feature_flag_called to events for the organization after the write."
            },
            "changed": {
                "help_text": "True when the write moved the organization to the target mode, or would on a dry run."
            },
            "left_above_mode": {
                "help_text": "True when the organization is above the target mode and stays there, because allow_downgrade is not set."
            },
        }


class StaffFlagEvaluationsModeResponseSerializer(serializers.Serializer):
    flag_evaluations_mode = serializers.ChoiceField(
        choices=FlagEvaluationsMode.choices, help_text="The target mode of the request."
    )
    dry_run = serializers.BooleanField(help_text="True when the request wrote nothing.")
    organizations = StaffOrganizationModeChangeSerializer(
        many=True, help_text="One entry per organization the request covers, oldest organization first."
    )


class FeatureFlagsStaffTeamConfigViewSet(viewsets.ViewSet):
    """
    Staff-only, unscoped read/write for TeamFeatureFlagsConfig: behavior rollout gates and the
    per-team overrides of the flag limit and the archived-flag limit.

    set() writes one team only, by design. Rollout settings are changed after staff verify SDK
    compatibility, and the limit overrides are per-customer capacity grants. Neither is a
    bulk operation, unlike the cache tools' rebuild and clear. flag_evaluations_mode belongs to the
    organization, and only set_flag_evaluations_mode() writes it, for the organizations of the given
    teams. It uses the same helpers as the set_flag_evaluations_mode command, including the guard
    against lowering an organization, and it writes every organization of a request in one
    transaction.

    set() takes partial updates: omit a setting to leave it unchanged, and send a limit override as
    null to clear it.

    Registered on the root router so it is not team-nested; staff act on teams they do not
    belong to, same as staff_cache.py / staff_teams.py.
    """

    # Not part of the public API scope model: access is gated entirely by IsStaffUser below,
    # not by a personal-API-key scope, so this stays out of the public OpenAPI/generated-client
    # surface (see posthog/api/documentation.py's INTERNAL handling).
    scope_object = "INTERNAL"
    permission_classes = [IsAuthenticated, IsStaffUser]
    # set() distinguishes an absent setting from one sent explicitly, and DRF's BooleanField
    # materializes an absent field as False for form-encoded bodies (see default_empty_html in
    # rest_framework/fields.py). Under FormParser a request meaning to set only the flag limit
    # would therefore also switch minimal_flag_called_events off, so restrict this to JSON.
    parser_classes = [JSONParser]

    @validated_request(
        query_serializer=StaffTeamConfigQuerySerializer,
        responses={200: OpenApiResponse(response=StaffTeamConfigListResponseSerializer)},
    )
    def list(self, request: request.Request, **kwargs) -> response.Response:
        # Dedupe (preserving order) so a caller passing the same id twice doesn't get duplicate
        # rows in `results`, matching staff_cache.py's handling of team_ids.
        team_ids: list[int] = list(dict.fromkeys(request.validated_query_data["team_ids"]))
        # Each team maps to its project root. The overrides and the flag counts are all
        # project-scoped: check_flag_limits_for_write reads the overrides off the root
        # (get_max_feature_flags_override_for_team) and counts through FeatureFlag.objects, whose
        # RootTeamManager rewrites team_id= to the root. Reading either off the environment team
        # would show a limit the validator does not enforce.
        team_rows = list(Team.objects.filter(id__in=team_ids).values_list("id", "parent_team_id", "organization_id"))
        root_team_id_by_team_id = {team_id: parent_team_id or team_id for team_id, parent_team_id, _ in team_rows}
        organization_id_by_team_id = {team_id: organization_id for team_id, _, organization_id in team_rows}
        root_team_ids = set(root_team_id_by_team_id.values())
        # Behavior rollouts stay per-team because evaluation readers key on the literal team, so
        # they come from each team's row. The capacity overrides come from the project root.
        config_by_team_id = TeamFeatureFlagsConfig.objects.in_bulk(team_ids)
        overrides_by_root_team_id = {
            team_id: (flag_override, archived_override)
            for team_id, flag_override, archived_override in TeamFeatureFlagsConfig.objects.filter(
                team_id__in=root_team_ids
            ).values_list("team_id", "max_feature_flags_override", "max_archived_feature_flags_override")
        }
        organization_config_by_id = get_organization_flag_evaluations_configs(set(organization_id_by_team_id.values()))
        # Staff reading this number next to the limit have to see the number the validator compares
        # against it, so both count through flags_counted_toward_limit.
        flag_count_by_root_team_id = dict(
            flags_counted_toward_limit()
            .filter(team_id__in=root_team_ids)
            .values("team_id")
            .annotate(count=Count("id"))
            .values_list("team_id", "count")
        )
        archived_count_by_root_team_id = dict(
            archived_flags()
            .filter(team_id__in=root_team_ids)
            .values("team_id")
            .annotate(count=Count("id"))
            .values_list("team_id", "count")
        )

        results = []
        for team_id in team_ids:
            if team_id not in root_team_id_by_team_id:
                continue
            root_team_id = root_team_id_by_team_id[team_id]
            # An unsaved instance stands in for a legacy team whose row predates this extension,
            # so the model's own field defaults answer for it rather than a second copy here.
            config = config_by_team_id.get(team_id) or TeamFeatureFlagsConfig()
            flag_override, archived_override = overrides_by_root_team_id.get(root_team_id, (None, None))
            results.append(
                _config_row(
                    team_id=team_id,
                    minimal_flag_called_events=config.minimal_flag_called_events,
                    property_matching_version=config.property_matching_version,
                    null_counts_as_not_set=config.null_counts_as_not_set,
                    max_feature_flags_override=flag_override,
                    max_archived_feature_flags_override=archived_override,
                    flag_evaluations_config=organization_config_by_id[organization_id_by_team_id[team_id]],
                    feature_flag_count=flag_count_by_root_team_id.get(root_team_id, 0),
                    archived_feature_flag_count=archived_count_by_root_team_id.get(root_team_id, 0),
                )
            )
        return response.Response({"results": results})

    @validated_request(
        request_serializer=StaffTeamConfigMutationSerializer,
        responses={200: OpenApiResponse(response=StaffTeamConfigSerializer)},
    )
    @action(methods=["POST"], detail=False)
    def set(self, request: request.Request, **kwargs) -> response.Response:
        validated = request.validated_data
        team_id: int = validated["team_id"]

        team = Team.objects.filter(id=team_id).first()
        if team is None:
            raise NotFound(f"Team {team_id} not found.")

        # The limits are enforced against the project's flags, and flag_limits reads the overrides
        # off the project root, so a row written here would never be read. Behavior rollouts stay
        # per-team because evaluation readers key on the literal team. This is why only the capacity
        # overrides are refused rather than the whole request.
        if PROJECT_SCOPED_SETTINGS & validated.keys() and team.parent_team_id is not None:
            raise serializers.ValidationError(
                f"Team {team_id} is an environment of project {team.parent_team_id}. Set flag limits on "
                f"team {team.parent_team_id}: they are enforced against the whole project's flags."
            )

        config = get_or_create_team_extension(team, TeamFeatureFlagsConfig)

        # Saving only the fields actually sent keeps two staff editing different settings on the
        # same team from overwriting each other.
        update_fields = [setting for setting in MUTABLE_SETTINGS if setting in validated]
        old_values = {setting: getattr(config, setting) for setting in update_fields}
        for setting in update_fields:
            setattr(config, setting, validated[setting])
        config.save(update_fields=update_fields)

        if CACHED_SETTING_DEFAULTS.keys() & validated.keys():
            # posthog.tasks.team_metadata sits under posthog.tasks, whose __init__ is a celery
            # autoimport aggregator that pulls in every task module — keep that off the API
            # router's import path by deferring it to call time. The local tasks module is
            # deferred for the same reason (it imports celery machinery).
            from posthog.tasks.team_metadata import update_team_metadata_cache_task  # noqa: PLC0415

            from products.feature_flags.backend.tasks import update_team_flags_cache  # noqa: PLC0415

            # /flags and /decide read this value out of team_metadata_hypercache, and local-eval
            # SDKs read it out of the flag-definitions blob, so the write above has no effect
            # until both caches are rebuilt. Re-sending an unchanged value rebuilds them anyway,
            # which is the way back from a failed cache write.
            update_team_metadata_cache_task.delay(team.id)
            update_team_flags_cache.delay(team.id)

        # old_value/new_value stay bound to minimal_flag_called_events under those names because
        # dashboards outside this repo were built on them before the endpoint took a second setting.
        changed_values: dict[str, Any] = {}
        for setting in update_fields:
            suffix = "value" if setting == "minimal_flag_called_events" else setting
            changed_values[f"old_{suffix}"] = old_values[setting]
            changed_values[f"new_{suffix}"] = validated[setting]

        logger.info(
            "flags_staff_team_config_updated",
            staff_user_id=request.user.id,
            was_impersonated=is_impersonated(request),
            team_id=team.id,
            updated_fields=update_fields,
            **changed_values,
        )

        # The row has to show the root's override, matching list() and the validator. A root team's
        # own config is already that, and an environment team reaches here only for rollout edits,
        # since the override write is refused above.
        return response.Response(
            _config_row(
                team_id=team.id,
                minimal_flag_called_events=config.minimal_flag_called_events,
                property_matching_version=config.property_matching_version,
                null_counts_as_not_set=config.null_counts_as_not_set,
                max_feature_flags_override=(
                    config.max_feature_flags_override
                    if team.parent_team_id is None
                    else get_max_feature_flags_override_for_team(team.parent_team_id)
                ),
                max_archived_feature_flags_override=(
                    config.max_archived_feature_flags_override
                    if team.parent_team_id is None
                    else get_max_archived_feature_flags_override_for_team(team.parent_team_id)
                ),
                flag_evaluations_config=get_organization_flag_evaluations_config(team.organization_id),
                feature_flag_count=flags_counted_toward_limit().filter(team_id=team.id).count(),
                archived_feature_flag_count=archived_flags().filter(team_id=team.id).count(),
            )
        )

    @validated_request(
        request_serializer=StaffFlagEvaluationsModeMutationSerializer,
        responses={200: OpenApiResponse(response=StaffFlagEvaluationsModeResponseSerializer)},
    )
    @action(methods=["POST"], detail=False)
    def set_flag_evaluations_mode(self, request: request.Request, **kwargs) -> response.Response:
        validated = request.validated_data
        mode = FlagEvaluationsMode(validated["flag_evaluations_mode"])
        allow_downgrade: bool = validated["allow_downgrade"]
        dry_run: bool = validated["dry_run"]

        team_ids: list[int] = validated["team_ids"]
        try:
            organizations = get_organizations_of_teams(team_ids)
        except UnknownIdsError as error:
            raise NotFound(str(error)) from error

        # One transaction across organizations, so the request applies in full or not at all.
        with transaction.atomic():
            changes = set_organizations_flag_evaluations_mode(
                organizations,
                mode,
                allow_downgrade=allow_downgrade,
                dry_run=dry_run,
                keep_writing_flag_calls_to_events=validated["keep_writing_flag_calls_to_events"],
            )

        if not dry_run:
            logger.info(
                "flags_staff_flag_evaluations_mode_updated",
                staff_user_id=request.user.id,
                was_impersonated=is_impersonated(request),
                flag_evaluations_mode=mode.value,
                allow_downgrade=allow_downgrade,
                keep_writing_flag_calls_to_events=validated["keep_writing_flag_calls_to_events"],
                team_ids=team_ids,
                organization_ids=[str(organization.id) for organization in organizations],
                organizations_changed=sum(change.changed for change in changes),
            )

        return response.Response(
            StaffFlagEvaluationsModeResponseSerializer(
                {"flag_evaluations_mode": mode.value, "dry_run": dry_run, "organizations": changes}
            ).data
        )
