"""Signals' consumers on the customer-facing GitHub App endpoint.

The registry imports this module on the first delivery, so it stays cheap: each handler defers
its own product import.
"""

from __future__ import annotations

from collections.abc import Mapping

from posthog.ingress.contracts import WebhookConsumer, WebhookDelivery

_TEAM_ACTIONS = frozenset({"created", "edited", "deleted"})
_MEMBERSHIP_ACTIONS = frozenset({"added", "removed"})


def _resolve_webhook_installation_id(delivery: WebhookDelivery) -> str | None:
    from_context = delivery.context.get("installation_id")
    if from_context:
        return from_context
    installation = delivery.payload.get("installation")
    raw_inst_id = installation.get("id") if isinstance(installation, Mapping) else None
    return str(raw_inst_id) if raw_inst_id is not None else None


def _is_supported_identity_event(event_type: str, action: str, payload: Mapping[str, object]) -> bool:
    if event_type == "team":
        return action in _TEAM_ACTIONS
    if event_type == "membership":
        return action in _MEMBERSHIP_ACTIONS and payload.get("scope") == "team"
    return False


def _extract_nonempty_str(mapping: Mapping[str, object], key: str) -> str | None:
    value = mapping.get(key)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _handle_github_identity_delivery(delivery: WebhookDelivery) -> None:
    from products.signals.backend.facade.github_identity import enqueue_github_identity_webhook  # noqa: PLC0415

    payload = delivery.payload
    installation_id = _resolve_webhook_installation_id(delivery)
    action = payload.get("action")
    if not installation_id or not isinstance(action, str):
        return
    if not _is_supported_identity_event(delivery.event_type, action, payload):
        return

    org_data = payload.get("organization")
    team_data = payload.get("team")
    if not isinstance(org_data, Mapping) or not isinstance(team_data, Mapping):
        return

    github_org_login = _extract_nonempty_str(org_data, "login")
    github_team_id = team_data.get("id")
    github_team_slug = _extract_nonempty_str(team_data, "slug")
    if not github_org_login or not isinstance(github_team_id, int) or not github_team_slug:
        return
    github_team_name = _extract_nonempty_str(team_data, "name") or github_team_slug

    member_data = payload.get("member") if delivery.event_type == "membership" else None
    member_login = _extract_nonempty_str(member_data, "login") if isinstance(member_data, Mapping) else None

    enqueue_github_identity_webhook(
        installation_id=installation_id,
        action=action,
        github_org_login=github_org_login,
        github_team_id=github_team_id,
        github_team_slug=github_team_slug,
        github_team_name=github_team_name,
        member_login=member_login,
    )


def _run_pull_request_comment(delivery: WebhookDelivery) -> None:
    from products.signals.backend.facade.github import accept_github_issue_comment  # noqa: PLC0415

    accept_github_issue_comment(delivery)


WEBHOOK_CONSUMERS = (
    WebhookConsumer(
        name="signals_pull_request_comments",
        provider="github",
        app="posthog",
        event_types=frozenset({"issue_comment"}),
        handler=_run_pull_request_comment,
    ),
    WebhookConsumer(
        name="signals_github_identity",
        provider="github",
        app="posthog",
        event_types=frozenset({"team", "membership"}),
        handler=_handle_github_identity_delivery,
    ),
)
