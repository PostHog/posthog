from __future__ import annotations

from collections.abc import Mapping

from posthog.ingress.contracts import WebhookConsumer, WebhookDelivery

from products.signals.backend.facade.github_identity import enqueue_github_identity_webhook

_TEAM_ACTIONS = frozenset({"created", "edited", "deleted"})
_MEMBERSHIP_ACTIONS = frozenset({"added", "removed"})


def _handle_github_identity_delivery(delivery: WebhookDelivery) -> None:
    payload = delivery.payload
    installation_id = delivery.context.get("installation_id")
    if not installation_id:
        installation = payload.get("installation")
        raw_inst_id = installation.get("id") if isinstance(installation, Mapping) else None
        if raw_inst_id is not None:
            installation_id = str(raw_inst_id)
    if not installation_id:
        return

    action = payload.get("action")
    if not isinstance(action, str):
        return

    if delivery.event_type == "team":
        if action not in _TEAM_ACTIONS:
            return
    elif delivery.event_type == "membership":
        if action not in _MEMBERSHIP_ACTIONS or payload.get("scope") != "team":
            return
    else:
        return

    org_data = payload.get("organization")
    team_data = payload.get("team")
    if not isinstance(org_data, Mapping) or not isinstance(team_data, Mapping):
        return

    github_org_login = org_data.get("login")
    github_team_id = team_data.get("id")
    github_team_slug = team_data.get("slug")
    github_team_name = team_data.get("name") or github_team_slug
    if (
        not isinstance(github_org_login, str)
        or not github_org_login.strip()
        or not isinstance(github_team_id, int)
        or not isinstance(github_team_slug, str)
        or not github_team_slug.strip()
        or not isinstance(github_team_name, str)
    ):
        return

    member_login: str | None = None
    if delivery.event_type == "membership":
        member_data = payload.get("member")
        if isinstance(member_data, Mapping) and isinstance(member_data.get("login"), str):
            member_login = member_data["login"].strip() or None

    enqueue_github_identity_webhook(
        installation_id=installation_id,
        action=action,
        github_org_login=github_org_login,
        github_team_id=github_team_id,
        github_team_slug=github_team_slug,
        github_team_name=github_team_name,
        member_login=member_login,
    )


WEBHOOK_CONSUMERS = (
    WebhookConsumer(
        name="signals_github_identity",
        provider="github",
        app="posthog",
        event_types=frozenset({"team", "membership"}),
        handler=_handle_github_identity_delivery,
    ),
)
