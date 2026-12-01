"""Forward GitHub App webhook deliveries onto the internal events topic.

The counterpart to ``products.slack_app.backend.slack_workflow_events``, and deliberately dumb in
the same way: resolve the PostHog projects behind the GitHub installation, then write the delivery
out as-is. A workflow's trigger config decides what it wants, and the CDP consumer evaluates that.

Registered by ``products/workflows/backend/webhook_consumers.py`` as the ``workflows`` consumer
on the GitHub App endpoint, which verifies the signature, parses the body, and dedupes redeliveries
before any consumer runs.
"""

import json
import uuid
from typing import Any

from django.conf import settings

import structlog

from posthog.github.installations import installation_integrations
from posthog.ingress.dispatch.database import is_statement_timeout
from posthog.models.instance_setting import get_instance_setting

from products.cdp.backend.internal_events import InternalEventEvent, produce_internal_event

logger = structlog.get_logger(__name__)

GITHUB_EVENT_RECEIVED_EVENT = "$github_event_received"

GITHUB_TRIGGER_EVENT_TYPES = ("issues", "issue_comment", "pull_request", "pull_request_review", "push")

_GITHUB_EVENT_NAMESPACE = uuid.UUID("2c9f5d71-8e4a-4b6d-9f13-7a5e0c2b8d64")

_MAX_EVENT_PAYLOAD_BYTES = 900_000

TRUSTED_AUTHOR_ASSOCIATIONS = ("OWNER", "MEMBER", "COLLABORATOR")


def _subject(payload: dict[str, Any]) -> dict[str, Any]:
    """The issue, pull request, comment or review the delivery is about, whichever it carries.

    A pull_request_review delivery carries both `review` and `pull_request`; the review is what
    the actor wrote, so it takes priority the same way a comment does over the issue it's on.
    """
    for key in ("comment", "review", "pull_request", "issue"):
        node = payload.get(key)
        if isinstance(node, dict):
            return node
    return {}


def _target(payload: dict[str, Any]) -> dict[str, Any]:
    """The pull request or issue a comment or review delivery is about.

    Only these two carry `title` and `number` - a comment or review object never does, so reading
    those fields off `_subject` silently emits null on two of the five supported event types.
    """
    for key in ("pull_request", "issue"):
        node = payload.get(key)
        if isinstance(node, dict):
            return node
    return {}


def _actor_has_write_access(event_type: str, subject: dict[str, Any]) -> bool:
    """Whether the actor behind this delivery can write to the repository.

    Anyone can open an issue or comment on a public repository, so the association is what
    separates a maintainer from a passer-by. A push needs write access to happen at all.
    """
    if event_type == "push":
        return True
    return subject.get("author_association") in TRUSTED_AUTHOR_ASSOCIATIONS


def _is_own_app_sender(sender: dict[str, Any]) -> bool:
    """Whether this delivery's sender is PostHog's own GitHub App bot.

    Unlike Slack, where each connected workspace can have its own app identity, one GitHub App
    per environment posts for every installation, so its slug is an instance setting rather than
    something resolved per-integration.
    """
    if sender.get("type") != "Bot":
        return False
    app_slug = get_instance_setting("GITHUB_APP_SLUG")
    return bool(app_slug) and sender.get("login") == f"{app_slug}[bot]"


def _redacted_github_event(event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    """The payload embedded on the event, with a push delivery's commit messages stripped.

    A push always gets ``actor_access: "write"``, because pushing needs write access. But a
    commit message is free text an external contributor can author (e.g. a squash-merged PR
    title), so a trusted pusher merging one would otherwise carry attacker-controlled text into a
    privileged step such as create-task. Keeps only the non-free-text commit id.
    """
    if event_type != "push":
        return payload

    redacted = dict(payload)
    commits = redacted.get("commits")
    if isinstance(commits, list):
        redacted["commits"] = [{"id": commit.get("id")} if isinstance(commit, dict) else commit for commit in commits]
    head_commit = redacted.get("head_commit")
    if isinstance(head_commit, dict):
        redacted["head_commit"] = {"id": head_commit.get("id")}
    return redacted


def _event_properties(event_type: str, payload: dict[str, Any], *, integration_id: int) -> dict[str, Any]:
    repository = payload.get("repository") or {}
    sender = payload.get("sender") or {}
    subject = _subject(payload)
    target = _target(payload)
    ref = payload.get("ref") or ""
    is_private = repository.get("private")

    properties: dict[str, Any] = {
        "integration_id": integration_id,
        "event_type": event_type,
        "action": payload.get("action"),
        "repository": (repository.get("full_name") or "").lower() or None,
        "repository_visibility": ("private" if is_private else "public") if is_private is not None else None,
        "sender": sender.get("login"),
        "bot_sender": sender.get("login") if sender.get("type") == "Bot" else None,
        "own_app": _is_own_app_sender(sender),
        "author_association": subject.get("author_association"),
        "actor_access": "write" if _actor_has_write_access(event_type, subject) else "read",
        "title": target.get("title"),
        "body": subject.get("body"),
        "review_state": subject.get("state") if event_type == "pull_request_review" else None,
        "number": target.get("number"),
        "url": subject.get("html_url"),
        "ref": ref,
        "branch": ref.removeprefix("refs/heads/") or (payload.get("pull_request") or {}).get("head", {}).get("ref"),
        "installation_id": (payload.get("installation") or {}).get("id"),
        "github_event": _redacted_github_event(event_type, payload),
    }

    if len(json.dumps(properties, default=str).encode("utf-8")) > _MAX_EVENT_PAYLOAD_BYTES:
        properties["github_event"] = {"truncated": True}

    return properties


def emit_github_event(event_type: str, payload: dict[str, Any], delivery_id: str) -> None:
    """Write one internal event per PostHog project connected to this GitHub installation.

    Never raises. This runs inside the webhook fan-out, which owes GitHub a fast response and
    shares the request with the tasks, conversations and loops handlers.
    """
    if not settings.GITHUB_WORKFLOW_TRIGGERS_ENABLED:
        return

    installation_id = (payload.get("installation") or {}).get("id")
    if installation_id is None:
        return

    try:
        integrations = installation_integrations(str(installation_id))
    except Exception as e:
        if is_statement_timeout(e):
            logger.warning(
                "github_workflow_event_integration_lookup_timed_out",
                installation_id=installation_id,
                delivery_id=delivery_id,
            )
        else:
            logger.exception("github_workflow_event_integration_lookup_failed", installation_id=installation_id)
        return

    distinct_id = str((payload.get("sender") or {}).get("login") or f"installation:{installation_id}")

    for integration in integrations:
        try:
            produce_internal_event(
                integration.team_id,
                InternalEventEvent(
                    event=GITHUB_EVENT_RECEIVED_EVENT,
                    distinct_id=distinct_id,
                    properties=_event_properties(event_type, payload, integration_id=integration.id),
                    uuid=str(uuid.uuid5(_GITHUB_EVENT_NAMESPACE, f"{integration.team_id}:{delivery_id or ''}")),
                ),
            )
        except Exception:
            logger.exception(
                "github_workflow_event_produce_failed",
                installation_id=installation_id,
                team_id=integration.team_id,
                delivery_id=delivery_id,
            )
