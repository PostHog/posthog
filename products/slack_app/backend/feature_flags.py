"""Feature-flag checks for the Slack app backend.

One module for every Slack-app flag check so rollouts are easy to find and audit.

A flag says a workspace opted into a rollout; it doesn't say the install can make
the Slack API calls the feature needs. So a gate that depends on scopes checks
both, and the scopes it requires are declared here next to its flag. Scopes are
read first — that's a dict lookup, while the flag check is a network call.

All gates share the same evaluation settings, so behaviour is uniform across the
surfaces:

- **Remote evaluation** (``only_evaluate_locally=False``) — no deployment needs a
  local-evaluation personal API key for these to work; evaluation goes through
  PostHog's flags endpoint with the project token.
- **Organization targeting** — the PostHog organization rides along as a group, so a
  rule like ``$group_key equals <org uuid>`` targets one customer.
- **Region targeting** — the deployment region rides along as the ``region``
  person property (via ``_region_properties``) so a flag rule like
  ``region equals DEV`` can target a single Cloud region.
- **Person targeting** — a gate told which PostHog user it is deciding for is keyed
  on that user, so the person's own record answers the rule. That makes the usual
  internal rollout rules work unchanged: ``email ends_with @posthog.com``, a cohort,
  any person property. Nothing here forwards those properties; the person already
  carries them. A gate deciding for a Slack user gets the linked user's distinct ID
  from ``slack_user_oauth.linked_posthog_distinct_id``, and falls back to the
  workspace before the person links.
- ``send_feature_flag_events=False`` — these are control checks, not analytics.
- **Fail-closed** — any error returns ``False`` so a flaky flag call never
  silently enables a feature for everyone.

The identity a gate is keyed on is also the identity it buckets on. So read a rollout
percentage on a user-keyed gate as a share of people rather than of workspaces, and
on a gate that falls back to the workspace as a mix of the two.
"""

from __future__ import annotations

import json
from urllib.parse import urlsplit

from django.core.cache import cache

import structlog
import posthoganalytics

from posthog.integrations import IntegrationRecord
from posthog.models.team import Team
from posthog.utils import get_instance_region

from products.slack_app.backend.services.slack_scopes import REQUIRED_SLACK_SCOPES, has_scopes

logger = structlog.get_logger(__name__)


SLACK_APP_AGENT_DESIGN_FLAG = "slack-app-agent-design"
SLACK_APP_FORKING_FLAG = "slack-app-forking"
SLACK_APP_ONBOARDING_FLAG = "slack-app-onboarding"
SLACK_APP_LINK_SEARCH_SCOPES_FLAG = "slack-app-link-search-scopes"
SLACK_APP_CONNECT_TOOL_FROM_CHAT_FLAG = "slack-app-connect-tool-from-chat"
SLACK_APP_DAILY_WORK_FOCUS_FLAG = "slack-app-daily-work-focus"
SLACK_APP_JEV_NEEDS_REPO_FLAG = "slack-app-jev-needs-repo"
SLACK_APP_SLACK_MCP_FLAG = "slack-app-slack-mcp"
SLACK_APP_DAILY_SUMMARY_FLAG = "slack-app-daily-summary"
SLACK_APP_DAILY_FOCUS_AGENT_FLAG = "slack-app-daily-focus-agent"
SLACK_APP_FRUSTRATION_GIF_FLAG = "slack-app-frustration-gif"
SLACK_APP_WEB_SETTINGS_FLAG = "slack-app-web-settings"
SLACK_APP_CHATGPT_APPS_FLAG = "slack-app-chatgpt-apps"
WEB_SETTINGS_FLAG_CACHE_SECONDS = 60
SLACK_APP_CHANNEL_CONTEXT_FLAG = "slack-app-channel-context"
SLACK_APP_ALERT_FOLLOWUP_INVITE_FLAG = "slack-app-alert-followup-invite"

# Reading a channel's topic and purpose is a `conversations.info` call, which needs the read scope.
CHANNEL_CONTEXT_REQUIRED_SCOPES: frozenset[str] = frozenset({"channels:read"})


# Linking a Slack identity to a PostHog user resolves the Slack profile and its email.
OAUTH_REQUIRED_SCOPES: frozenset[str] = frozenset({"users:read", "users:read.email"})

# The DM/agent surface needs the base coding-agent scopes plus the assistant container scopes.
# Kept separate from REQUIRED_SLACK_SCOPES so the mention flow isn't gated on im:history.
ASSISTANT_REQUIRED_SCOPES: frozenset[str] = REQUIRED_SLACK_SCOPES | frozenset({"assistant:write", "im:history"})


def _region_properties() -> dict[str, str]:
    """The deployment region as a person property, shared by every gate so a
    ``region equals DEV`` rule targets one Cloud region. Falls back to ``dev``
    when the region is unset (local), matching the value dev rules target."""
    return {"region": get_instance_region() or "dev"}


def _organization_id(integration: IntegrationRecord) -> str:
    return str(Team.objects.values_list("organization_id", flat=True).get(id=integration.team_id))


def _workspace_flag_enabled(
    flag: str,
    integration: IntegrationRecord,
    *,
    failure_log_key: str,
    distinct_id: str | None = None,
    on_error: bool = False,
) -> bool:
    """Evaluate one gate under the settings this module documents.

    The uniformity the docstring above promises is only real if there is one place that
    spells it out. A gate that needs more than a flag — scopes, say — checks that itself
    and calls this for the flag half.

    ``distinct_id`` identifies the PostHog user the check is being made for, and becomes
    the identity the flag resolves against. It is a distinct ID rather than a user id so
    a caller can pass what it already holds.
    Without one the gate falls back to the Slack workspace, which no person rule can
    match.

    ``on_error`` is the answer when the flag cannot be evaluated. The SDK returns None for
    that, or raises.
    """
    try:
        enabled = posthoganalytics.feature_enabled(
            flag,
            distinct_id or f"slack_workspace:{integration.integration_id}",
            groups={"organization": _organization_id(integration)},
            person_properties=_region_properties(),
            only_evaluate_locally=False,
            send_feature_flag_events=False,
        )
    except Exception:
        logger.exception(failure_log_key, integration_id=integration.id)
        return on_error
    return on_error if enabled is None else bool(enabled)


def is_slack_app_oauth_enabled(integration: IntegrationRecord) -> bool:
    """Gate for the Slack user-identity OAuth link feature, covering both backend
    (offering the invite button, accepting the link callback, listing/starting
    from settings) and frontend (rendering the Slack card in Personal
    integrations) decisions. Linking resolves the Slack profile and its email,
    so the install must hold the identity scopes."""
    return has_scopes(integration, OAUTH_REQUIRED_SCOPES)


def is_slack_app_agent_design_enabled(integration: IntegrationRecord, distinct_id: str | None = None) -> bool:
    """Gate for the agent-design plan-block streaming surface on Slack task runs.
    Posts through the ``chat:write`` the mention flow already requires, so this is the
    flag alone.

    ``distinct_id`` identifies the PostHog user whose run this is. The decision is about
    that person's run, so the flag resolves against them and an internal rollout can name
    them the way every other one does. Without it the gate falls back to the workspace.
    """
    return _workspace_flag_enabled(
        SLACK_APP_AGENT_DESIGN_FLAG,
        integration,
        failure_log_key="slack_app_agent_design_feature_flag_check_failed",
        distinct_id=distinct_id,
    )


def is_slack_app_jev_needs_repo_enabled(integration: IntegrationRecord, distinct_id: str | None) -> bool:
    """Gate for asking Jev whether a mention needs code before any repository is picked.

    ``distinct_id`` is the PostHog user who mentioned the app. Off, repository selection
    keeps the cascade it had before: one connected repository is used without asking.
    """
    return _workspace_flag_enabled(
        SLACK_APP_JEV_NEEDS_REPO_FLAG,
        integration,
        failure_log_key="slack_app_jev_needs_repo_feature_flag_check_failed",
        distinct_id=distinct_id,
    )


def is_slack_app_byos_enabled(
    integration: IntegrationRecord, distinct_id: str | None, *, adapter: str = "codex"
) -> bool:
    """Gate for Slack runs that bill to the user's own plan.

    Follows the tasks rollout for that plan. A Slack run marked for a plan whose rollout
    is off fails when it starts, so Slack must never mark one.
    ``distinct_id`` is the PostHog user whose plan the run would use.
    """
    from products.tasks.backend.facade import api as tasks_facade  # noqa: PLC0415 — keeps tasks off this import path

    return tasks_facade.own_subscription_cloud_enabled(
        adapter, distinct_id=distinct_id, organization_id=_organization_id(integration)
    )


def is_slack_app_chatgpt_apps_setting_enabled(integration: IntegrationRecord, distinct_id: str | None) -> bool:
    """Gate for the personal setting that keeps the apps on a ChatGPT plan out of Slack runs.

    ``distinct_id`` is the PostHog user whose plan the run uses. Off, Slack runs keep the apps
    the plan has, as they did before the setting existed.
    A failed evaluation counts as on, so a flag outage cannot give thread participants the
    apps of an owner who kept them off.
    """
    return _workspace_flag_enabled(
        SLACK_APP_CHATGPT_APPS_FLAG,
        integration,
        failure_log_key="slack_app_chatgpt_apps_feature_flag_check_failed",
        distinct_id=distinct_id,
        on_error=True,
    )


def is_slack_app_assistant_enabled(integration: IntegrationRecord) -> bool:
    """Gate for the DM assistant: the install must hold the scopes the DM surface
    calls — ``im:history`` in particular, without which the assistant would answer
    once and then go deaf to follow-ups."""
    return has_scopes(integration, ASSISTANT_REQUIRED_SCOPES)


def is_slack_app_forking_enabled(integration: IntegrationRecord) -> bool:
    """Gate for the fork menu under a reply.

    A fork can land in a DM and be answered there, so it inherits the assistant
    surface's scope requirements wholesale — ``im:history`` in particular, without
    which the forked thread would answer once and then go deaf to follow-ups.
    Gating on the assistant scopes rather than its flag keeps the two rollouts
    independent: a workspace can get forking without opting into cold-start DMs.

    Keyed on the Slack workspace like its neighbours, not the team: the menu hangs off
    a reply, and a workspace connected to two projects would otherwise show it on some
    replies and not others.
    """
    if not has_scopes(integration, ASSISTANT_REQUIRED_SCOPES):
        return False
    return _workspace_flag_enabled(
        SLACK_APP_FORKING_FLAG,
        integration,
        failure_log_key="slack_app_forking_feature_flag_check_failed",
    )


def is_slack_app_link_search_scopes_enabled(integration: IntegrationRecord, distinct_id: str | None) -> bool:
    """The account link asks for the search scopes only once the Slack app manifest declares them. Slack refuses an
    authorize request for an undeclared scope, so this flag guards every account link, not only the onboarding."""
    return _workspace_flag_enabled(
        SLACK_APP_LINK_SEARCH_SCOPES_FLAG,
        integration,
        failure_log_key="slack_app_link_search_scopes_feature_flag_check_failed",
        distinct_id=distinct_id,
    )


def is_slack_app_slack_mcp_enabled(integration: IntegrationRecord, distinct_id: str | None) -> bool:
    """The Slack account link also connects the person's Slack MCP."""
    return _workspace_flag_enabled(
        SLACK_APP_SLACK_MCP_FLAG,
        integration,
        failure_log_key="slack_app_slack_mcp_feature_flag_check_failed",
        distinct_id=distinct_id,
    )


def is_slack_app_connect_tool_from_chat_enabled(integration: IntegrationRecord, distinct_id: str | None) -> bool:
    return _workspace_flag_enabled(
        SLACK_APP_CONNECT_TOOL_FROM_CHAT_FLAG,
        integration,
        failure_log_key="slack_app_connect_tool_from_chat_feature_flag_check_failed",
        distinct_id=distinct_id,
    )


def is_slack_app_daily_work_focus_enabled(integration: IntegrationRecord, distinct_id: str | None) -> bool:
    return _workspace_flag_enabled(
        SLACK_APP_DAILY_WORK_FOCUS_FLAG,
        integration,
        failure_log_key="slack_app_daily_work_focus_feature_flag_check_failed",
        distinct_id=distinct_id,
    )


def is_slack_app_web_settings_enabled(integration: IntegrationRecord) -> bool:
    """Gate for the settings that people change on the web: channel settings apply only while it is on. The
    decision is about the workspace's organization, not about one person, so no distinct ID is passed.

    The Slack webhook can check it more than once for one message, and a remote evaluation can take seconds, so
    the decision is kept for a minute."""
    cache_key = f"slack_app_web_settings_flag:{_organization_id(integration)}:{integration.integration_id}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    enabled = _workspace_flag_enabled(
        SLACK_APP_WEB_SETTINGS_FLAG,
        integration,
        failure_log_key="slack_app_web_settings_feature_flag_check_failed",
    )
    cache.set(cache_key, enabled, timeout=WEB_SETTINGS_FLAG_CACHE_SECONDS)
    return enabled


def is_slack_app_web_settings_enforced(integration: IntegrationRecord) -> bool:
    """The same flag as ``is_slack_app_web_settings_enabled``, for a setting that restricts what PostHog may do.

    A failed evaluation counts as on, so a flag outage cannot lift a restriction an admin turned on. The answer is
    cached apart from the other gate, because the two answer a failure differently."""
    cache_key = f"slack_app_web_settings_enforced_flag:{_organization_id(integration)}:{integration.integration_id}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    enabled = _workspace_flag_enabled(
        SLACK_APP_WEB_SETTINGS_FLAG,
        integration,
        failure_log_key="slack_app_web_settings_feature_flag_check_failed",
        on_error=True,
    )
    cache.set(cache_key, enabled, timeout=WEB_SETTINGS_FLAG_CACHE_SECONDS)
    return enabled


def is_slack_app_channel_context_enabled(integration: IntegrationRecord) -> bool:
    """Gate for building a channel's context from Slack. The context belongs to the channel, not to one person,
    so no distinct ID is passed."""
    return has_scopes(integration, CHANNEL_CONTEXT_REQUIRED_SCOPES) and _workspace_flag_enabled(
        SLACK_APP_CHANNEL_CONTEXT_FLAG,
        integration,
        failure_log_key="slack_app_channel_context_feature_flag_check_failed",
    )


def is_slack_app_alert_followup_invite_enabled(integration: IntegrationRecord) -> bool:
    """Gate for inviting a channel to mention the bot under an alert PostHog posts. The invite asks for a
    mention, so only an install that can answer one qualifies. A legacy install gets nothing here, not the
    setup link, because reinstalling is a separate funnel. The alert belongs to the channel, so no distinct
    ID is passed."""
    return has_scopes(integration, REQUIRED_SLACK_SCOPES) and _workspace_flag_enabled(
        SLACK_APP_ALERT_FOLLOWUP_INVITE_FLAG,
        integration,
        failure_log_key="slack_app_alert_followup_invite_feature_flag_check_failed",
    )


def is_slack_app_daily_focus_agent_enabled(integration: IntegrationRecord, distinct_id: str | None) -> bool:
    """The daily work focus runs as an agent that reads Slack through the person's Slack MCP, instead of the search,
    classifiers and channel index."""
    return _workspace_flag_enabled(
        SLACK_APP_DAILY_FOCUS_AGENT_FLAG,
        integration,
        failure_log_key="slack_app_daily_focus_agent_feature_flag_check_failed",
        distinct_id=distinct_id,
    )


def is_slack_app_daily_summary_enabled(integration: IntegrationRecord, distinct_id: str | None) -> bool:
    """The daily work focus also tells the person what moved in the channels they share with the bot."""
    return _workspace_flag_enabled(
        SLACK_APP_DAILY_SUMMARY_FLAG,
        integration,
        failure_log_key="slack_app_daily_summary_feature_flag_check_failed",
        distinct_id=distinct_id,
    )


# The bot shows a payload GIF inside customer workspaces, so a flag edit must not be able to pick any image on the
# internet. Only PostHog's own Cloudinary account qualifies.
_ALLOWED_GIF_HOST = "res.cloudinary.com"
_ALLOWED_GIF_PATH_PREFIX = "/dmukukwp6/"


def is_allowed_gif_url(url: object) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.hostname == _ALLOWED_GIF_HOST
        and parts.port is None
        and not parts.username
        and not parts.password
        and parts.path.startswith(_ALLOWED_GIF_PATH_PREFIX)
    )


def slack_app_frustration_gif_urls(integration: IntegrationRecord, distinct_id: str | None) -> tuple[str, ...] | None:
    """The GIFs from the flag payload ``{"gif_urls": [...]}``, or ``None`` when the flag is off. The payload lets the
    team change the GIFs without a deploy. Only URLs on PostHog's own asset host pass (``is_allowed_gif_url``).
    A missing or malformed payload gives an empty tuple, and the caller then uses its default GIFs."""
    try:
        result = posthoganalytics.get_feature_flag_result(
            SLACK_APP_FRUSTRATION_GIF_FLAG,
            distinct_id or f"slack_workspace:{integration.integration_id}",
            groups={"organization": _organization_id(integration)},
            person_properties=_region_properties(),
            only_evaluate_locally=False,
            send_feature_flag_events=False,
        )
    except Exception:
        logger.exception("slack_app_frustration_gif_feature_flag_check_failed", integration_id=integration.id)
        return None
    if result is None or not result.enabled:
        return None
    payload = result.payload
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            return ()
    urls = payload.get("gif_urls") if isinstance(payload, dict) else None
    if not isinstance(urls, list):
        return ()
    return tuple(url for url in urls if is_allowed_gif_url(url))


def is_slack_app_onboarding_enabled(integration: IntegrationRecord, distinct_id: str | None) -> bool:
    """Decided for the person who would get the thread, who is usually not linked to a PostHog user yet. Each step
    checks its own scopes."""
    return _workspace_flag_enabled(
        SLACK_APP_ONBOARDING_FLAG,
        integration,
        failure_log_key="slack_app_onboarding_feature_flag_check_failed",
        distinct_id=distinct_id,
    )
