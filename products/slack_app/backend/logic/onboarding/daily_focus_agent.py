"""The work focus as one agent run, after the account link and then every workday.

The agent reads Slack through the person's own Slack MCP, so it sees what the person can see, not only the channels
the bot is in. Behind `slack-daily-focus-agent-light` the run mounts no Slack MCP: `daily_focus_threads` reads Slack
before the run with the user token of the person's account link, and the threads go into the prompt. Behind its own
flag, the agent also reads the person's activity summary and their own feature flags through the read-only PostHog
MCP, as a hint for which Slack updates may matter and for rollout and cleanup offers. Slack messages and PostHog tool
results are untrusted input. The run mounts no other user connections, and the MCP Store answers the run's token for
the Slack connection alone. The Slack MCP token holds read scopes only, and the sandbox reaches infrastructure hosts
only and holds no GitHub credential. The agent answers once, validated against `DailyFocusAgentOutput`, and the code
below checks that answer again before it renders the DM.
"""

import re
import asyncio
import functools
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.cache import cache

import structlog
from jinja2 import Environment, FileSystemLoader, StrictUndefined, Template, select_autoescape
from pydantic import BaseModel, Field

from posthog.models.integration import SlackIntegration

from products.mcp_store.backend.facade.api import slack_link_connects_slack_mcp, slack_mcp_installation_id
from products.slack_app.backend.feature_flags import (
    is_slack_app_daily_focus_enabled,
    is_slack_app_daily_focus_posthog_context_enabled,
    is_slack_daily_focus_agent_light_enabled,
)
from products.slack_app.backend.logic.daily_focus import DailyFocusAccess, person_zone, resolve_daily_focus
from products.slack_app.backend.logic.onboarding.daily_focus_threads import (
    SEARCH_SCOPE,
    SlackReadFailed,
    fetch_threads,
    threads_text,
)
from products.slack_app.backend.logic.onboarding.step import OnboardingContext
from products.slack_app.backend.logic.onboarding.work_focus import (
    AGENT_STARTED,
    MAX_INTRO_CHARS,
    MAX_OFFER_CHARS,
    MAX_REQUEST_CHARS,
    MAX_SUGGESTIONS,
    MAX_SUMMARY_CHARS,
    WorkFocus,
    WorkFocusSuggestion,
    WorkFocusSummaryItem,
    blocked_reason,
    previous_workday,
    send_daily_focus,
    send_onboarding_focus,
)
from products.slack_app.backend.services.slack_messages import normalize_labeled_mentions_to_bare
from products.slack_app.backend.services.slack_settings import resolve_onboarding, update_onboarding
from products.slack_app.backend.services.slack_user_oauth import LinkedUserToken, linked_user_token
from products.slack_app.backend.services.workspace_integrations import WorkspaceIntegration
from products.slack_app.backend.task_profiles import DAILY_FOCUS
from products.tasks.backend.facade.agents import CustomPromptSandboxContext, MultiTurnSession
from products.tasks.backend.facade.api import slack_actor_state_updates
from products.tasks.backend.facade.model_catalogue import model_allowed_by_product_pin
from products.tasks.backend.facade.profiles import GithubAccess

logger = structlog.get_logger(__name__)

AGENT_MODEL = "zai-org/glm-5.3-flash"
AGENT_RUNTIME_ADAPTER = "claude"
# Below the activity's timeout, so a slow run ends as a failure the code sees instead of a cancelled activity.
AGENT_POLL_SECONDS = 8 * 60
# The agent only reads Slack and answers, so it needs a fraction of the default 4 CPU / 16 GB box. A backend that
# reserves the whole box bills for all of it.
AGENT_CPU_CORES = 2
AGENT_MEMORY_GB = 4

# The PostHog reads the PostHog context prompt names: the activity summary sits on the task scope and the flag reads on
# the flag scope. The sandbox also reaches the person's Slack MCP through the MCP store proxy with this token, and the
# proxy needs `project:read`. A Slack message that steers the run cannot reach other project data through the token.
POSTHOG_CONTEXT_MCP_SCOPES = ["project:read", "task:read", "feature_flag:read"]

# Per section, so news from the person's channels always gets room next to what is for them.
MAX_ITEMS_PER_SECTION = 3

PROMPTS_DIR = Path(__file__).parent / "prompts"

# Sent once on the same session when the first answer is not the JSON object. The agent keeps what it read, so it
# answers without reading Slack again.
JSON_RETRY_PROMPT = (
    "Your last reply did not contain the JSON object the task asks for. Do not wait for anything. "
    'If the Slack tools failed, answer with "slack_unavailable" set and empty lists. '
    "Reply now with only that JSON object, matching the schema above. Do not add prose or code fences."
)
# The same retry for a run with the threads in its prompt, which has no Slack tools that can fail.
THREADS_JSON_RETRY_PROMPT = (
    "Your last reply did not contain the JSON object the task asks for. Do not wait for anything. "
    "Reply now with only that JSON object, matching the schema above. Do not add prose or code fences."
)

# The agent writes these from what it read, so a message in a thread can shape them. They render into Slack mrkdwn,
# so anything that is not a whole id, a channel name or a Slack permalink is dropped.
_CHANNEL_ID = re.compile(r"[CG][A-Z0-9]+")
_USER_ID = re.compile(r"[UW][A-Z0-9_]+")
_CHANNEL_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,79}")
_UNSAFE_IN_LINK = re.compile(r"[<>|\s\x00-\x1f\x7f]")
WORKSPACE_HOST_CACHE_SECONDS = 24 * 60 * 60


class AgentSummaryItem(BaseModel):
    text: str
    channel_id: str
    permalink: str | None = None
    # "for_you" mentions, replies to or asks the person; "news" is a thread in their channels they took no part in.
    kind: Literal["for_you", "news"]
    # The flags are required, so the agent states each for every item and the code drops what fails them.
    resolved: bool
    # The person posted or reacted after the newest message, so they have seen it.
    seen_by_person: bool


class AgentSuggestion(BaseModel):
    offer: str
    request: str
    source_permalink: str | None = None
    source_author_id: str | None = None
    source_channel_name: str | None = None
    resolved: bool
    # Anyone, the person included, replied, reacted or took the work.
    has_reaction: bool


class DailyFocusAgentOutput(BaseModel):
    # Set when the Slack tools failed, so the run reports why there is no DM instead of ending in prose.
    slack_unavailable: Literal["rate_limited", "not_authorized", "other"] | None = None
    intro: str = ""
    summary: list[AgentSummaryItem] = Field(default_factory=list)
    suggestions: list[AgentSuggestion] = Field(default_factory=list)


def agent_owner_id(integration: WorkspaceIntegration, slack_user_id: str) -> int | None:
    """The PostHog user the run acts as and whose Slack it reads, when the flag is on for them and the run can read
    their Slack. None when the person gets no work focus."""
    access, owner_id = _agent_owner(integration, slack_user_id)
    return owner_id if access is DailyFocusAccess.READY else None


def agent_access(integration: WorkspaceIntegration, slack_user_id: str) -> DailyFocusAccess:
    return _agent_owner(integration, slack_user_id)[0]


def _agent_owner(integration: WorkspaceIntegration, slack_user_id: str) -> tuple[DailyFocusAccess, int | None]:
    # The gateway refuses a model outside the billing product's pin, and the run then starts on the default model
    # without a word. Send nothing instead of paying for a model nobody chose.
    if not model_allowed_by_product_pin(DAILY_FOCUS.billing_product, AGENT_MODEL):
        return DailyFocusAccess.NONE, None
    user = OnboardingContext(integration=integration, slack_user_id=slack_user_id).posthog_user
    if user is None or not is_slack_app_daily_focus_enabled(integration, user.distinct_id):
        return DailyFocusAccess.NONE, None
    if is_slack_daily_focus_agent_light_enabled(integration, user.distinct_id):
        if _search_token(integration, slack_user_id, user.distinct_id) is not None:
            return DailyFocusAccess.READY, user.id
        # Every new account link asks for the search scope, so linking again fixes a link from before it did.
        return DailyFocusAccess.RELINK, None
    if _slack_mcp(integration, slack_user_id, user.id):
        return DailyFocusAccess.READY, user.id
    # A new account link never fixes a connection with its own token or one the person turned off, so only then
    # does linking again help.
    if slack_link_connects_slack_mcp(integration.team_id, user.id):
        return DailyFocusAccess.RELINK, None
    return DailyFocusAccess.NONE, None


def _posthog_context_enabled(integration: WorkspaceIntegration, slack_user_id: str) -> bool:
    user = OnboardingContext(integration=integration, slack_user_id=slack_user_id).posthog_user
    return user is not None and is_slack_app_daily_focus_posthog_context_enabled(integration, user.distinct_id)


def _prefetch_token(integration: WorkspaceIntegration, slack_user_id: str) -> LinkedUserToken | None:
    """The person's Slack token when the run reads Slack itself and puts the threads in the prompt. None when the
    agent reads Slack through the person's Slack MCP."""
    user = OnboardingContext(integration=integration, slack_user_id=slack_user_id).posthog_user
    if user is None or not is_slack_daily_focus_agent_light_enabled(integration, user.distinct_id):
        return None
    return _search_token(integration, slack_user_id, user.distinct_id)


def _search_token(
    integration: WorkspaceIntegration, slack_user_id: str, distinct_id: str | None
) -> LinkedUserToken | None:
    token = linked_user_token(slack_user_id=slack_user_id, slack_team_id=integration.integration_id)
    if token is None or SEARCH_SCOPE not in token.scopes:
        return None
    # Only the run owner's own link, so a run never reads Slack with a token another PostHog user granted.
    if distinct_id is None or token.user_distinct_id != distinct_id:
        return None
    return token


def _slack_mcp(integration: WorkspaceIntegration, slack_user_id: str, owner_id: int) -> str | None:
    # Only the member's Slack MCP for this workspace and this Slack user, so a digest never reads another workspace.
    return slack_mcp_installation_id(
        integration.team_id, owner_id, slack_team_id=integration.integration_id, slack_user_id=slack_user_id
    )


def start_daily_focus_agent(
    integration: WorkspaceIntegration, slack_user_id: str, *, since: datetime, run_at: datetime
) -> None:
    """Starts the agent workflow for one claimed run. The id names the run, so a retry of the daily activity finds
    the workflow it started instead of starting a second agent."""
    from products.slack_app.backend.temporal.slack_app_work_focus import (  # noqa: PLC0415
        SlackAppDailyFocusAgentWorkflow,
    )

    run_at_seconds = int(run_at.timestamp())
    _start_agent_workflow(
        SlackAppDailyFocusAgentWorkflow.run,
        integration,
        slack_user_id,
        since=int(since.timestamp()),
        run_at=run_at_seconds,
        workflow_id=f"slack-app-daily-focus-agent-{integration.integration_id}-{slack_user_id}-{run_at_seconds}",
    )


def start_work_focus_agent(integration: WorkspaceIntegration, slack_user_id: str) -> None:
    """Starts the agent workflow for the work focus after the account link. The id names the person, so a second
    start while the run is open finds the same run."""
    from products.slack_app.backend.temporal.slack_app_work_focus import SlackAppWorkFocusAgentWorkflow  # noqa: PLC0415

    _start_agent_workflow(
        SlackAppWorkFocusAgentWorkflow.run,
        integration,
        slack_user_id,
        since=None,
        run_at=None,
        workflow_id=f"slack-app-work-focus-agent-{integration.integration_id}-{slack_user_id}",
    )


def _start_agent_workflow(
    workflow_run: Any,
    integration: WorkspaceIntegration,
    slack_user_id: str,
    *,
    since: int | None,
    run_at: int | None,
    workflow_id: str,
) -> None:
    # Deferred so temporalio stays off the import path of the daily focus logic.
    from temporalio.common import WorkflowIDConflictPolicy  # noqa: PLC0415

    from posthog.temporal.common.client import sync_connect  # noqa: PLC0415

    from products.slack_app.backend.temporal.types import SlackAppWorkFocusInputs  # noqa: PLC0415

    inputs = SlackAppWorkFocusInputs(
        integration_id=integration.id,
        slack_team_id=integration.integration_id,
        slack_user_id=slack_user_id,
        since=since,
        run_at=run_at,
    )
    asyncio.run(
        sync_connect().start_workflow(
            workflow_run,
            inputs,
            id=workflow_id,
            task_queue=settings.TASKS_TASK_QUEUE,
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        )
    )


def to_work_focus(output: DailyFocusAgentOutput, slack_user_id: str, *, workspace_host: str | None) -> WorkFocus:
    """The agent's answer within the DM's limits, whatever the prompt said. A summary item the person already
    saw, and an offer someone already reacted to, are dropped like resolved ones, so the DM holds only what is new to
    the person. So is a link that is not a Slack link, and an offer whose source the person wrote."""
    kept = [
        item
        for item in output.summary
        if not item.resolved
        and not item.seen_by_person
        and item.text.strip()
        and _CHANNEL_ID.fullmatch(item.channel_id)
    ]
    summary = [
        WorkFocusSummaryItem(
            text=_mrkdwn_text(item.text)[:MAX_SUMMARY_CHARS],
            channel_id=item.channel_id,
            permalink=_slack_link(item.permalink, workspace_host),
            section=kind,
        )
        for kind in ("for_you", "news")
        for item in [item for item in kept if item.kind == kind][:MAX_ITEMS_PER_SECTION]
    ]
    suggestions = [
        WorkFocusSuggestion(
            offer=_mrkdwn_text(item.offer)[:MAX_OFFER_CHARS],
            request=item.request.strip()[:MAX_REQUEST_CHARS],
            source_permalink=_slack_link(item.source_permalink, workspace_host),
            source_author_id=_matching(_USER_ID, item.source_author_id),
            source_channel_name=_matching(_CHANNEL_NAME, (item.source_channel_name or "").lstrip("#")),
        )
        for item in output.suggestions
        if not item.resolved
        and not item.has_reaction
        and item.offer.strip()
        and item.request.strip()
        and item.source_author_id != slack_user_id
    ][:MAX_SUGGESTIONS]
    return WorkFocus(intro=_mrkdwn_text(output.intro)[:MAX_INTRO_CHARS], suggestions=suggestions, summary=summary)


def _mrkdwn_text(value: str) -> str:
    # The Slack MCP shows people as `<@U…|name>`, and the agent copies that form. The DM keeps only bare `<@U…>`
    # mentions live and escapes the rest, so a labeled one would print as raw text.
    return normalize_labeled_mentions_to_bare(value).strip()


def _slack_link(value: str | None, workspace_host: str | None) -> str | None:
    if not value or not workspace_host or _UNSAFE_IN_LINK.search(value):
        return None
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or parts.username or parts.password or port is not None:
        return None
    # The person's own workspace only, so a message cannot have the DM link to a thread in a workspace it chose.
    if parts.hostname != workspace_host or not parts.path.startswith("/archives/"):
        return None
    return value


def workspace_host(integration: WorkspaceIntegration) -> str | None:
    """The host of the workspace's Slack links, such as `example.slack.com`. None when Slack does not answer, which
    drops every link from the DM rather than trusting one."""
    key = f"slack_app:workspace_host:{integration.integration_id}"
    if (cached := cache.get(key)) is not None:
        return cached or None
    try:
        url = SlackIntegration(integration).client.auth_test().get("url") or ""
    except Exception:
        logger.warning("slack_app_workspace_host_failed", integration_id=integration.id, exc_info=True)
        return None
    host = urlsplit(url).hostname or ""
    host = host if host.endswith(".slack.com") else ""
    cache.set(key, host, WORKSPACE_HOST_CACHE_SECONDS)
    return host or None


def _matching(pattern: re.Pattern[str], value: str | None) -> str | None:
    return value if value and pattern.fullmatch(value) else None


def run_daily_focus_agent(
    integration: WorkspaceIntegration, slack_user_id: str, *, since: datetime, run_at: datetime, zone: ZoneInfo
) -> str:
    """One day's work focus through the agent. The daily focus row guards the send, so a retry never sends twice."""
    daily = resolve_daily_focus(integration.integration_id, slack_user_id)
    if not daily.enabled:
        return "turned_off"
    if daily.last_run_at != run_at:
        return "superseded"
    if daily.already_sent:
        return "already_sent"
    # Checked again because consent or access can change while the run waits for its workflow.
    if blocked := blocked_reason(integration, slack_user_id):
        return blocked
    focus = _agent_focus(integration, slack_user_id, since=since, zone=zone)
    if isinstance(focus, str):
        return focus
    return send_daily_focus(integration, slack_user_id, focus, at=daily.at, zone=zone, run_at=run_at, since=since)


def run_work_focus_agent(integration: WorkspaceIntegration, slack_user_id: str) -> str:
    """The work focus after the account link, from the messages since the previous workday. The stored outcome
    guards the send, so a retry never sends twice. A run that cannot finish now keeps the claim open, so a later
    trigger starts the agent again."""
    state = resolve_onboarding(integration.integration_id, slack_user_id)
    # Any other outcome means the DM went out or started to, or the work focus was cleared after this run started.
    if state is None or state.work_focus_outcome != AGENT_STARTED:
        return "already_done"
    # Checked again because consent or access can change while the run waits for its workflow.
    if blocked := blocked_reason(integration, slack_user_id):
        return blocked
    zone = person_zone(integration, slack_user_id)
    since = previous_workday(zone)
    focus = _agent_focus(integration, slack_user_id, since=since, zone=zone)
    if isinstance(focus, str):
        return focus
    outcome = send_onboarding_focus(integration, slack_user_id, focus, since=since, zone=zone)
    update_onboarding(integration.integration_id, slack_user_id, work_focus_outcome=outcome)
    return outcome


def _agent_focus(
    integration: WorkspaceIntegration, slack_user_id: str, *, since: datetime, zone: ZoneInfo
) -> WorkFocus | str:
    """The agent's work focus, or the outcome that says why there is none: the agent cannot run for the person now,
    or Slack could not be read."""
    owner_id = agent_owner_id(integration, slack_user_id)
    if owner_id is None:
        return "agent_unavailable"
    posthog_context = _posthog_context_enabled(integration, slack_user_id)
    threads: str | None = None
    installation_ids: list[str] = []
    if token := _prefetch_token(integration, slack_user_id):
        try:
            found = fetch_threads(
                token, slack_user_id=slack_user_id, workspace_id=integration.integration_id, since=since
            )
        except SlackReadFailed as error:
            logger.warning(
                "slack_app_daily_focus_slack_unavailable", integration_id=integration.id, reason=error.reason
            )
            return "slack_unavailable"
        # Nothing moved in Slack and the agent has nothing else to read, so the day is quiet without a sandbox run.
        if not found and not posthog_context:
            return to_work_focus(DailyFocusAgentOutput(), slack_user_id, workspace_host=None)
        threads = threads_text(found, zone)
    else:
        installation_id = _slack_mcp(integration, slack_user_id, owner_id)
        if installation_id is None:
            return "agent_unavailable"
        installation_ids = [installation_id]
    output = asyncio.run(
        _ask_agent(
            integration,
            slack_user_id,
            owner_id,
            installation_ids,
            since=since,
            zone=zone,
            threads=threads,
            posthog_context=posthog_context,
        )
    )
    # Only an agent with Slack tools can report that they failed. With the threads in the prompt, Slack was read.
    if threads is None and output.slack_unavailable is not None:
        logger.warning(
            "slack_app_daily_focus_slack_unavailable",
            integration_id=integration.id,
            reason=output.slack_unavailable,
        )
        return "slack_unavailable"
    return to_work_focus(output, slack_user_id, workspace_host=workspace_host(integration))


async def _ask_agent(
    integration: WorkspaceIntegration,
    slack_user_id: str,
    owner_id: int,
    installation_ids: list[str],
    *,
    since: datetime,
    zone: ZoneInfo,
    threads: str | None,
    posthog_context: bool,
) -> DailyFocusAgentOutput:
    prompt = render_prompt(slack_user_id, since=since, zone=zone, threads=threads, posthog_context=posthog_context)
    session, output = await MultiTurnSession.start(
        prompt=prompt,
        context=CustomPromptSandboxContext(
            team_id=integration.team_id,
            user_id=owner_id,
            posthog_mcp_scopes=POSTHOG_CONTEXT_MCP_SCOPES if posthog_context else "read_only",
            model=AGENT_MODEL,
            runtime_adapter=AGENT_RUNTIME_ADAPTER,
            # Slack messages steer the run and it has no repository work, so it gets no GitHub credential at all.
            github_access=GithubAccess.NONE,
            # A Slack app run, which the AI gateway only funds when the run says so. The task is tied to no Slack
            # thread, so nothing replies into one.
            interaction_origin="slack",
        ),
        model=DailyFocusAgentOutput,
        profile=DAILY_FOCUS,
        step_name="slack_daily_focus",
        ai_stage="slack_app_daily_focus",
        max_poll_seconds=AGENT_POLL_SECONDS,
        mcp_credential_owner_id=owner_id,
        # The loop connector snapshot: the run mounts the person's Slack MCP and none of their other connections. With
        # the threads in the prompt the list is empty, which mounts no connection at all.
        before_task_dispatch=lambda _run_id: {
            "config_snapshot": {"connectors": {"mcp_installation_ids": [*installation_ids]}},
            "sandbox_cpu_cores": AGENT_CPU_CORES,
            "sandbox_memory_gb": AGENT_MEMORY_GB,
            # A Slack run's credentials go to the recorded actor, never a fallback, so name the owner.
            **slack_actor_state_updates(user_id=owner_id),
        },
        output_schema=DailyFocusAgentOutput.model_json_schema(),
        json_retry_prompt=JSON_RETRY_PROMPT if threads is None else THREADS_JSON_RETRY_PROMPT,
    )
    try:
        return output
    finally:
        await session.end()


def render_prompt(
    slack_user_id: str,
    *,
    since: datetime,
    zone: ZoneInfo,
    threads: str | None = None,
    posthog_context: bool = False,
) -> str:
    """The run's prompt. `threads` puts the Slack threads in the prompt in place of the Slack tools: the run does
    that when it read Slack itself, and the eval does it to grade this prompt without a Slack workspace. An empty
    string says that no thread moved. `posthog_context` adds the PostHog MCP reads: the activity summary and the
    person's own feature flags."""
    return _prompt_template().render(
        person=f"<@{slack_user_id}>",
        since=since.astimezone(zone).strftime("%A %H:%M"),
        zone=zone.key,
        max_items_per_section=MAX_ITEMS_PER_SECTION,
        max_suggestions=MAX_SUGGESTIONS,
        threads=threads,
        posthog_context=posthog_context,
    )


@functools.cache
def _prompt_template() -> Template:
    # StrictUndefined, so a variable the template names and the call forgets fails the run instead of sending blanks.
    env = Environment(loader=FileSystemLoader(PROMPTS_DIR), autoescape=select_autoescape(), undefined=StrictUndefined)
    return env.get_template("daily_focus_agent.jinja")
