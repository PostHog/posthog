"""Tie exceptions raised on the Slack app's webhook paths to the Slack workspace and project they serve.

Temporal activities get the same properties from ``properties_to_log`` on their input dataclasses, which the
PostHog client interceptor reads when an activity or workflow fails.
"""

from __future__ import annotations

import posthoganalytics

from products.slack_app.backend.services.workspace_integrations import WorkspaceIntegration


def tag_slack_error_context(slack_team_id: str | None, integration: WorkspaceIntegration | None = None) -> None:
    """Tag the current PostHog context with the Slack workspace and, when resolved, the PostHog project.

    ``PosthogContextMiddleware`` opens one context per request and captures an unhandled view exception inside
    it, so the tags reach error tracking. Events captured later in the same request get them too, and an explicit
    event property wins over a tag of the same name. Outside a context this does nothing.
    """
    if slack_team_id:
        posthoganalytics.tag("slack_team_id", slack_team_id)
    if integration is not None:
        posthoganalytics.tag("team_id", integration.team_id)
        posthoganalytics.tag("organization_id", str(integration.team.organization_id))
