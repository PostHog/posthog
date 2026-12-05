from products.hogs.backend.board import read_topic_artifact, send_task_message, task_conversation, topic_artifacts
from products.hogs.backend.child_input import answer_child
from products.hogs.backend.delegation import spawn_child, wait_for_children
from products.hogs.backend.facade.contracts import RuleOptions, SetupLimits
from products.hogs.backend.goal_checks import check_goals
from products.hogs.backend.routines import add_topic_context, bind_topic_routine, routine_details
from products.hogs.backend.scouts import create_topic_scout, set_topic_scout_enabled
from products.hogs.backend.service import (
    bind_conversation,
    changes,
    chat_models,
    command,
    create_topic,
    files,
    list_topics,
    read_file,
    read_topic,
    stop_chat,
    topic_budget,
    topic_context,
    topic_snapshot,
    upload,
    write_topic_file,
)
from products.hogs.backend.sources import (
    add_topic_source,
    posthog_candidates,
    posthog_search_entities,
    provider_candidates,
    search_server,
    source_providers,
    source_servers,
)
from products.hogs.backend.topic_domain import (
    rules as _rules,
    setup as _setup,
)


def rule_options() -> RuleOptions:
    return RuleOptions(
        actions=_rules.ENFORCED_ACTIONS,
        reply_action_pattern=_rules.REPLY_ACTION_PATTERN,
        unsupported_message=_rules.UNSUPPORTED_RULE,
    )


def is_rule_effect_supported(effect: str, action: str) -> bool:
    return _rules.enforced_rule({"effect": {effect: action}})


def setup_limits() -> SetupLimits:
    return SetupLimits(**_setup.SETUP_LIMITS)


__all__ = [
    "is_rule_effect_supported",
    "rule_options",
    "setup_limits",
    "posthog_search_entities",
    "add_topic_source",
    "posthog_candidates",
    "provider_candidates",
    "source_providers",
    "search_server",
    "source_servers",
    "answer_child",
    "bind_conversation",
    "add_topic_context",
    "bind_topic_routine",
    "routine_details",
    "changes",
    "check_goals",
    "chat_models",
    "topic_context",
    "command",
    "create_topic",
    "create_topic_scout",
    "spawn_child",
    "wait_for_children",
    "set_topic_scout_enabled",
    "files",
    "list_topics",
    "read_file",
    "read_topic",
    "topic_snapshot",
    "topic_budget",
    "task_conversation",
    "topic_artifacts",
    "read_topic_artifact",
    "send_task_message",
    "stop_chat",
    "upload",
    "write_topic_file",
]
