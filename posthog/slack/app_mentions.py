"""App mention hooks registered from AppConfig.ready(); keep free of Django and heavy imports."""

from __future__ import annotations

from collections.abc import Callable

import structlog

from posthog.dataclasses import frozen

logger = structlog.get_logger(__name__)


@frozen
class AppMention:
    """A Slack message that mentions the PostHog app, as the Slack app hands it over."""

    # The text after the app's own mention, as plain text: links unwrapped to their URLs and
    # Slack's entities decoded.
    text: str
    slack_team_id: str
    slack_user_id: str
    channel: str
    thread_ts: str
    message_ts: str
    # The Slack integration the mention came in on. The answer goes out through it.
    integration_id: int
    integration_team_id: int
    # The PostHog accounts the requester may act as. First the one the Slack app resolved for them,
    # the account its agent acts as: their linked account, else the member of a connected
    # organization with their Slack email. Then every other account linked to their Slack user.
    user_ids: tuple[int, ...]
    # Organizations that connected this Slack workspace. A command reaches only their projects.
    organization_ids: tuple[str, ...]


@frozen
class AppMentionHandler:
    may_handle: Callable[[str], bool]
    handle: Callable[[AppMention], str | None]


_handlers: dict[str, AppMentionHandler] = {}


def register_app_mention_handler(name: str, handler: AppMentionHandler) -> None:
    _handlers[name] = handler


def may_handle_app_mention(text: str) -> bool:
    for name, handler in _handlers.items():
        try:
            if handler.may_handle(text):
                return True
        except Exception:
            logger.exception("slack_app_mention_filter_failed", handler=name)
    return False


def dispatch_app_mention(mention: AppMention) -> str | None:
    for name, handler in _handlers.items():
        try:
            action = handler.handle(mention)
        except Exception:
            logger.exception("slack_app_mention_handler_failed", handler=name)
            continue
        if action is not None:
            return action
    return None
