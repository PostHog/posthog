from dataclasses import field
from datetime import timedelta
from typing import Literal

from products.warehouse_sources.sources.sdk import IncrementalField, frozen, incremental_field

CHANNEL_IO_BASE_URL = "https://api.channel.io"
CHANNEL_IO_API_VERSION = "2026-06-01"

PAGE_LIMIT = 500
# `from` and `to` on the user chat and message lists may span 30 days at most.
MAX_FILTER_RANGE = timedelta(days=30)
# The user chat list returns one state at a time. With no `state` it returns only opened chats.
USER_CHAT_STATES: tuple[str, ...] = ("opened", "snoozed", "queued", "initial", "missed", "closed")
# The call log list has no paging and allows 90 days per request. Shorter windows keep each response small.
CALL_LOG_RANGE = timedelta(days=30)
# Recipients listed with `state=sent` are every user the message reached. Their rows hold the view, click and
# goal times too.
RECIPIENT_STATE = "sent"
RECIPIENT_TIMESTAMP_KEYS: tuple[str, ...] = ("sent", "view", "goal", "click")

EndpointKind = Literal["list", "user_chats", "messages", "recipients", "call_logs"]


@frozen
class ChannelIOEndpoint:
    name: str
    path: str
    # The response key that holds the rows.
    data_key: str
    primary_keys: tuple[str, ...] = ("id",)
    kind: EndpointKind = "list"
    partition_key: str | None = None
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    # Recipients: the list endpoint whose rows fill `{parent_id}` in the path.
    parent: str | None = None


ENDPOINTS: dict[str, ChannelIOEndpoint] = {
    "user_chats": ChannelIOEndpoint(
        name="user_chats",
        path="/open/user-chats",
        data_key="userChats",
        kind="user_chats",
        partition_key="createdAt",
        incremental_fields=[incremental_field("deskUpdatedAt")],
    ),
    "messages": ChannelIOEndpoint(
        name="messages",
        path="/open/user-chats/{user_chat_id}/messages",
        data_key="messages",
        primary_keys=("chatId", "id"),
        kind="messages",
        partition_key="createdAt",
        incremental_fields=[incremental_field("userChatDeskUpdatedAt")],
    ),
    "managers": ChannelIOEndpoint(name="managers", path="/open/managers", data_key="managers"),
    "groups": ChannelIOEndpoint(name="groups", path="/open/groups", data_key="groups"),
    "chat_tags": ChannelIOEndpoint(name="chat_tags", path="/open/chat-tags", data_key="chatTags"),
    "bots": ChannelIOEndpoint(name="bots", path="/open/bots", data_key="bots"),
    "campaigns": ChannelIOEndpoint(name="campaigns", path="/open/mkt/campaigns", data_key="campaigns"),
    "one_time_msgs": ChannelIOEndpoint(
        name="one_time_msgs", path="/open/mkt/one-time-msgs", data_key="oneTimeMsgs", partition_key="createdAt"
    ),
    "campaign_users": ChannelIOEndpoint(
        name="campaign_users",
        path="/open/mkt/campaigns/{parent_id}/campaign-users",
        data_key="campaignUsers",
        primary_keys=("campaignId", "userId"),
        kind="recipients",
        parent="campaigns",
    ),
    "one_time_msg_users": ChannelIOEndpoint(
        name="one_time_msg_users",
        path="/open/mkt/one-time-msgs/{parent_id}/one-time-msg-users",
        data_key="oneTimeMsgUsers",
        primary_keys=("oneTimeMsgId", "userId"),
        kind="recipients",
        parent="one_time_msgs",
    ),
    # The body is a bare list, and a call log has no id.
    "call_logs": ChannelIOEndpoint(
        name="call_logs",
        path="/open/meet/call/log",
        data_key="",
        primary_keys=("channelId", "createdAt", "from", "to"),
        kind="call_logs",
        partition_key="createdAt",
    ),
}

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: endpoint.incremental_fields for name, endpoint in ENDPOINTS.items()
}
