"""Slack direct messages to a PostHog team member, sent by a workflow's Slack step."""

from products.workflows.backend.services.slack_team_member_dm import send_team_member_slack_dm

__all__ = ["send_team_member_slack_dm"]
