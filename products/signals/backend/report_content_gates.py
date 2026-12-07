"""Organization-level rollout gates for report content and lifecycle.

The checks live in their own module because they need `Team` and the flag client.
Report models and Temporal payloads import `report_metrics.py` during process setup,
so that module must not import these dependencies.

A metric gate binds every writer, not only the authoring agent: a stored metric definition is also a
query that the refresh path runs later.
"""

from uuid import UUID

from django.conf import settings

import structlog
import posthoganalytics

from posthog.models.team.team import Team
from posthog.ph_client import feature_enabled_or_false

logger = structlog.get_logger(__name__)

REPORT_METRICS_FLAG = "signals-report-metrics"
REPORT_MONITORING_FLAG = "signals-report-monitoring"
INBOX_CARDS_LINK_RELATED_REPORTS_FLAG = "inbox-cards-link-related-reports"
FIRST_REPORT_EMAIL_FLAG = "signals-first-report-email"
RESEARCH_REVIEWER_SELECTION_FLAG = "signals-research-reviewer-selection"
RESEARCH_ASSIGNEE_EVIDENCE_FLAG = "signals-research-assignee-evidence"
INBOX_SORT_CACHE_FLAG = "inbox-sort-cache"
INBOX_CACHED_FILTERS_FLAG = "signals-inbox-cached-filters"
INBOX_SLACK_SECTION_BLOCKS_FLAG = "signals-inbox-slack-section-blocks"
INBOX_SLACK_STATE_BUTTONS_FLAG = "signals-inbox-slack-state-buttons"


def _organization_flag_enabled(
    flag: str, organization_id: UUID, *, enable_in_debug: bool = True, only_evaluate_locally: bool = False
) -> bool:
    """Read one organization-keyed rollout flag.

    The flag is evaluated for every call. Content flags are on
    in DEBUG for local coverage; lifecycle flags can require explicit enablement. It fails closed,
    because a flag-service error must not add content to reports of an organization that is not opted in.
    """
    if settings.DEBUG and enable_in_debug:
        return True
    try:
        return feature_enabled_or_false(
            flag,
            str(organization_id),
            groups={"organization": str(organization_id)},
            group_properties={"organization": {"id": str(organization_id)}},
            send_feature_flag_events=False,
            only_evaluate_locally=only_evaluate_locally,
        )
    except Exception:
        logger.warning(
            "signals report content flag check failed", flag=flag, organization_id=organization_id, exc_info=True
        )
        return False


def _team_flag_enabled(
    flag: str, team_id: int, *, enable_in_debug: bool = True, only_evaluate_locally: bool = False
) -> bool:
    """The `team_id` adapter for callers that hold an id instead of a `Team`, such as a Temporal
    activity input. Fails closed, so a team that cannot be read gets no report content."""
    if settings.DEBUG and enable_in_debug:
        return True
    try:
        organization_id = Team.objects.values_list("organization_id", flat=True).get(id=team_id)
    except Exception:
        logger.warning(
            "signals report content flag check could not resolve the team", flag=flag, team_id=team_id, exc_info=True
        )
        return False
    return _organization_flag_enabled(
        flag, organization_id, enable_in_debug=enable_in_debug, only_evaluate_locally=only_evaluate_locally
    )


def organization_report_metrics_enabled(organization_id: UUID) -> bool:
    return _organization_flag_enabled(REPORT_METRICS_FLAG, organization_id)


def team_report_metrics_enabled(team_id: int) -> bool:
    return _team_flag_enabled(REPORT_METRICS_FLAG, team_id)


def team_first_report_email_enabled(team_id: int) -> bool:
    return _team_flag_enabled(FIRST_REPORT_EMAIL_FLAG, team_id, enable_in_debug=False)


def organization_report_monitoring_enabled(organization_id: UUID) -> bool:
    return _organization_flag_enabled(
        REPORT_MONITORING_FLAG, organization_id, enable_in_debug=False, only_evaluate_locally=True
    )


def team_report_monitoring_enabled(team_id: int) -> bool:
    return _team_flag_enabled(REPORT_MONITORING_FLAG, team_id, enable_in_debug=False, only_evaluate_locally=True)


def organization_inbox_card_links_enabled(organization_id: UUID) -> bool:
    return _organization_flag_enabled(
        INBOX_CARDS_LINK_RELATED_REPORTS_FLAG, organization_id, enable_in_debug=False, only_evaluate_locally=True
    )


def team_pr_monitoring_enabled(team_id: int) -> bool:
    return _team_flag_enabled("signals-monitor-pr", team_id, enable_in_debug=False, only_evaluate_locally=True)


def team_research_reviewer_selection_enabled(team_id: int) -> bool:
    return _team_flag_enabled(RESEARCH_REVIEWER_SELECTION_FLAG, team_id)


def team_may_be_in_research_reviewer_selection(team_id: int) -> bool:
    """Whether the team could be in the reviewer-selection trial, for a caller whose safe side is "yes".

    Autostart excludes scout picks from the task identity inside the trial, so a team read or flag
    read that fails, or a flag with no value, must count as in the trial. Only an explicit `False`
    from the flag service rules the team out.
    """
    if settings.DEBUG:
        return True
    try:
        organization_id = Team.objects.values_list("organization_id", flat=True).get(id=team_id)
        enabled = posthoganalytics.feature_enabled(
            RESEARCH_REVIEWER_SELECTION_FLAG,
            str(organization_id),
            groups={"organization": str(organization_id)},
            group_properties={"organization": {"id": str(organization_id)}},
            send_feature_flag_events=False,
        )
    except Exception:
        logger.warning("signals reviewer selection flag check failed", team_id=team_id, exc_info=True)
        return True
    return enabled is not False


def team_research_assignee_evidence_enabled(team_id: int) -> bool:
    return _team_flag_enabled(RESEARCH_ASSIGNEE_EVIDENCE_FLAG, team_id, enable_in_debug=False)


def organization_inbox_cached_filters_enabled(organization_id: UUID) -> bool:
    return _organization_flag_enabled(
        INBOX_CACHED_FILTERS_FLAG, organization_id, enable_in_debug=False, only_evaluate_locally=True
    )


def organization_inbox_slack_section_blocks_enabled(organization_id: UUID) -> bool:
    return _organization_flag_enabled(
        INBOX_SLACK_SECTION_BLOCKS_FLAG, organization_id, enable_in_debug=False, only_evaluate_locally=True
    )


def organization_inbox_slack_state_buttons_enabled(organization_id: UUID) -> bool:
    return _organization_flag_enabled(
        INBOX_SLACK_STATE_BUTTONS_FLAG, organization_id, enable_in_debug=False, only_evaluate_locally=True
    )


def organization_inbox_sort_cache_enabled(organization_id: UUID) -> bool:
    return _organization_flag_enabled(
        INBOX_SORT_CACHE_FLAG, organization_id, enable_in_debug=False, only_evaluate_locally=True
    )
