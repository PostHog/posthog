from products.hogs.backend.board import read_topic_artifact, send_task_message, task_conversation, topic_artifacts
from products.hogs.backend.delegation import (
    respond_to_need,
    respond_to_proposal,
    spawn_child,
    stop_work_from_chat,
    wait_for_children,
    withdraw_need,
)
from products.hogs.backend.facade.contracts import RuleOptions
from products.hogs.backend.report_turns import submit_report_next_step
from products.hogs.backend.routines import add_topic_context, bind_topic_routine, edit_topic_from_chat, routine_details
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
from products.hogs.backend.topic_domain import rules as _rules


def rule_options() -> RuleOptions:
    return RuleOptions(
        actions=_rules.ENFORCED_ACTIONS,
        reply_action_pattern=_rules.REPLY_ACTION_PATTERN,
        unsupported_message=_rules.UNSUPPORTED_RULE,
    )


def is_rule_effect_supported(effect: str, action: str) -> bool:
    return _rules.enforced_effect(effect, action)


__all__ = [
    "is_rule_effect_supported",
    "rule_options",
    "posthog_search_entities",
    "add_topic_source",
    "posthog_candidates",
    "provider_candidates",
    "source_providers",
    "search_server",
    "source_servers",
    "bind_conversation",
    "add_topic_context",
    "edit_topic_from_chat",
    "respond_to_proposal",
    "respond_to_need",
    "withdraw_need",
    "submit_report_next_step",
    "stop_work_from_chat",
    "bind_topic_routine",
    "routine_details",
    "changes",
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
