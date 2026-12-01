from datetime import datetime
from uuid import NAMESPACE_URL, UUID, uuid5

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from posthog.exceptions_capture import capture_exception
from posthog.models.team.team import Team
from posthog.models.user import User
from posthog.ph_client import get_feature_flag_or_none, ph_scoped_capture
from posthog.utils import get_instance_region

from products.signals.backend.github_optional import GITHUB_OPTIONAL_FLAG
from products.signals.backend.inbox_status import has_active_watcher, has_report_history
from products.signals.backend.models import SignalTeamConfig
from products.signals.backend.onboarding_completion import InboxOnboardingReconciler, RepositoryCheckUnavailable

EXPERIMENT_KEY = "self-driving-githubless-onboarding"


def lock_onboarding_organization(organization_id: UUID) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [f"githubless-onboarding:{organization_id}"]
        )


def organization_is_ineligible(organization_id: UUID) -> bool:
    for project in Team.objects.filter(organization_id=organization_id).select_related(
        "signal_team_config", "parent_team"
    ):
        config = getattr(project, "signal_team_config", None)
        onboarding = (config.onboarding or {}) if config else {}
        if onboarding.get("completed_at") or (
            not onboarding.get("draft") and (has_report_history(project.id) or has_active_watcher(project))
        ):
            return True
        if project.parent_team_id:
            continue
        key = str(project.uuid)
        pilot = get_feature_flag_or_none(
            GITHUB_OPTIONAL_FLAG,
            key,
            groups={"project": key},
            group_properties={"project": {"id": project.id, "uuid": key}},
            send_feature_flag_events=False,
        )
        if pilot is True:
            return True
        if pilot is not False:
            raise RepositoryCheckUnavailable()
    return False


def send_exposure(entry: SignalTeamConfig) -> None:
    state = entry.onboarding or {}
    if not state.get("githubless_exposure_pending"):
        return
    org = state["githubless_exposure_org"]
    variant = state["githubless_onboarding_variant"]
    with ph_scoped_capture(raise_on_error=True, event_region=get_instance_region()) as capture:
        capture(
            event="$experiment_exposure",
            distinct_id=org,
            uuid=str(uuid5(NAMESPACE_URL, f"{EXPERIMENT_KEY}/{org}")),
            timestamp=datetime.fromisoformat(state["githubless_exposure_at"]),
            groups={"organization": org, "project": str(entry.team.uuid)},
            properties={
                "$feature_flag": EXPERIMENT_KEY,
                "$feature_flag_response": variant,
                f"$feature/{EXPERIMENT_KEY}": variant,
                "project_id": entry.team_id,
                "baseline_github_access": False,
            },
        )
    with transaction.atomic():
        entry = SignalTeamConfig.objects.select_for_update().get(pk=entry.pk)
        entry.onboarding = {**(entry.onboarding or {}), "githubless_exposure_pending": False}
        entry.save(update_fields=["onboarding", "updated_at"])


def is_experiment_traffic(team: Team, user: User) -> bool:
    return (
        get_instance_region() in ("US", "EU")
        and not settings.DEMO
        and not team.is_demo
        and not (team.parent_team and team.parent_team.is_demo)
        and str(team.organization_id) not in settings.POSTHOG_INTERNAL_ORG_IDS
        and not user.is_staff
        and not user.email.lower().endswith("@posthog.com")
    )


def organization_entry(organization_id: UUID) -> SignalTeamConfig | None:
    return (
        SignalTeamConfig.objects.filter(
            team__organization_id=organization_id, onboarding__githubless_exposure_org=str(organization_id)
        )
        .select_related("team")
        .first()
    )


def enter_onboarding(team: Team) -> tuple[str | None, bool | None]:
    org = str(team.organization_id)
    entry = organization_entry(team.organization_id)
    if entry is None:
        variant = get_feature_flag_or_none(
            EXPERIMENT_KEY,
            org,
            groups={"organization": org},
            group_properties={"organization": {"id": org}},
            send_feature_flag_events=False,
        )
        if variant not in ("control", "test"):
            return None, None
        if organization_is_ineligible(team.organization_id):
            return None, None
        if InboxOnboardingReconciler(team.id).has_repository():
            return None, True
        with transaction.atomic():
            lock_onboarding_organization(team.organization_id)
            entry = organization_entry(team.organization_id)
            if entry is None:
                if (
                    SignalTeamConfig.objects.filter(
                        team__organization_id=team.organization_id, onboarding__completed_at__isnull=False
                    )
                    .exclude(onboarding__completed_at=None)
                    .exists()
                ):
                    return None, None
                entry = SignalTeamConfig.objects.select_for_update().get(team_id=team.id)
                entry.onboarding = {
                    **(entry.onboarding or {}),
                    "githubless_exposure_org": org,
                    "githubless_exposure_at": timezone.now().isoformat(),
                    "githubless_exposure_pending": True,
                    "githubless_onboarding_variant": variant,
                }
                entry.save(update_fields=["onboarding", "updated_at"])
                entry.team = team
        has_repository = False
    else:
        has_repository = InboxOnboardingReconciler(team.id).has_repository()
    try:
        send_exposure(entry)
    except Exception as error:
        # A committed assignment stays in the exposure retry queue even if the entrant never returns.
        capture_exception(error)
    return (entry.onboarding or {})["githubless_onboarding_variant"], has_repository
