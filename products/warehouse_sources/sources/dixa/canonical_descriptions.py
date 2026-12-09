"""Canonical, documentation-sourced descriptions for Dixa endpoints and columns.

Sourced from the official Dixa API reference (https://docs.dixa.io/) — both the main API
(dev.dixa.io/v1) and the Exports API (exports.dixa.io/v1). Keyed by the endpoint names in
`settings.py` `DIXA_ENDPOINTS`, which match the `ExternalDataSchema.name` of a synced Dixa table.
Columns absent here fall back to LLM enrichment.
"""

from products.warehouse_sources.sources.sdk import CanonicalDescriptions

CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "conversations": {
        "description": "A customer service conversation from the Dixa Exports API, with timing and handling metrics.",
        "docs_url": "https://docs.dixa.io/openapi/dixa-api/v1/tag/Conversation-Export/",
        "columns": {
            "id": "Unique identifier for the conversation.",
            "csid": "Conversation (case) sequence identifier shown in the Dixa UI.",
            "channel": "Channel the conversation came through (e.g. email, chat, phone).",
            "status": "Current status of the conversation (e.g. open, pending, closed).",
            "direction": "Direction of the conversation (inbound or outbound).",
            "subject": "Subject line of the conversation.",
            "queue_id": "Identifier of the queue the conversation was assigned to.",
            "assignee_id": "Identifier of the agent assigned to the conversation.",
            "requester_id": "Identifier of the end user who initiated the conversation.",
            "created_at": "Time at which the conversation was created, as a Unix timestamp (ms).",
            "updated_at": "Time at which the conversation was last updated, as a Unix timestamp (ms).",
            "closed_at": "Time at which the conversation was closed, as a Unix timestamp (ms).",
            "tags": "Tags applied to the conversation.",
        },
    },
    "conversation_messages": {
        "description": "A single message exchanged in a conversation, fetched per synced conversation.",
        "docs_url": "https://docs.dixa.io/openapi/dixa-api/v1/tag/Messages/",
        "columns": {
            "id": "Unique identifier for the message.",
            "conversation_id": "Identifier of the conversation the message belongs to.",
            "conversation_updated_at": "Time at which the parent conversation was last updated, as a Unix timestamp (ms).",
            "authorId": "Identifier of the agent or end user who wrote the message.",
            "externalId": "Identifier the message carries in the originating system, when it has one.",
            "createdAt": "Time at which the message was created.",
            "attributes": "Channel-specific payload of the message, including its content, direction and attachments.",
        },
    },
    "conversation_ratings": {
        "description": "A satisfaction survey response or offer for a conversation. A survey with several questions returns one row per question, all sharing the same rating id.",
        "docs_url": "https://docs.dixa.io/openapi/dixa-api/v1/tag/Ratings/",
        "columns": {
            "id": "Identifier of the survey the rating belongs to. Shared by every question of the same survey.",
            "conversation_id": "Identifier of the conversation that was rated.",
            "conversation_updated_at": "Time at which the parent conversation was last updated, as a Unix timestamp (ms).",
            "ratingScore": "Score the end user gave, absent while the rating is only offered.",
            "ratingType": "Type of the rating question (Csat, Nps or ThumbsUpOrDown).",
            "ratingComment": "Free-text comment the end user left with the rating.",
            "conversationChannel": "Channel the rated conversation came through.",
            "agentId": "Identifier of the agent the rating is attributed to.",
            "userId": "Identifier of the end user the survey was sent to.",
            "ratingStatus": "Status of the rating (Unscheduled, Offered, Rated, Scheduled or Cancelled).",
            "language": "Language the survey was presented in.",
            "timestamps": "Times at which the rating was created, scheduled, offered and last modified.",
        },
    },
    "conversation_notes": {
        "description": "A note that an agent adds to a conversation in Dixa. Each sync reads the full conversation history and requests notes for each conversation.",
        "docs_url": "https://docs.dixa.io/openapi/dixa-api/v1/conversations/getconversationsconversationidnotes",
        "columns": {
            "id": "Unique identifier for the note.",
            "conversation_id": "Identifier of the conversation in the conversations table.",
            "csid": "Conversation number that Dixa returns with the note.",
            "authorId": "Identifier of the agent who wrote the note.",
            "createdAt": "Time at which the note was created.",
            "message": "Text of the note.",
        },
    },
    "conversation_flows": {
        "description": "A flow that routes conversations for a channel in Dixa.",
        "docs_url": "https://docs.dixa.io/openapi/dixa-api/v1/conversations/getconversationsflows",
        "columns": {
            "id": "Unique identifier for the flow.",
            "name": "Name of the flow.",
            "channel": "Channel that uses the flow, such as email or phone.",
            "contactEndpointId": "Identifier of the contact endpoint for the flow.",
        },
    },
    "conversation_activity_log": {
        "description": "A state change on a conversation — assignment, status change, transfer, tagging — across the whole organization.",
        "docs_url": "https://docs.dixa.io/openapi/dixa-api/v1/tag/Conversations/",
        "columns": {
            "id": "Unique identifier for the activity log entry.",
            "conversationId": "Identifier of the conversation the activity happened on.",
            "activityTimestamp": "Time at which the activity happened.",
            "activityType": "Deprecated activity type name.",
            "_type": "Type of the activity, for example ConversationAssigned or ConversationClosed.",
            "author": "Agent or end user who caused the activity.",
            "attributes": "Activity-specific detail, for example the queue a conversation was transferred to.",
        },
    },
    "teams": {
        "description": "A team that agents are grouped into.",
        "docs_url": "https://docs.dixa.io/openapi/dixa-api/v1/tag/Teams/",
        "columns": {
            "id": "Unique identifier for the team.",
            "name": "Name of the team.",
        },
    },
    "team_members": {
        "description": "Membership of an agent or admin in a team. One row per agent per team.",
        "docs_url": "https://docs.dixa.io/openapi/dixa-api/v1/tag/Teams/",
        "columns": {
            "team_id": "Identifier of the team the member belongs to.",
            "id": "Identifier of the agent or admin.",
            "name": "Name of the agent or admin.",
            "email": "Email address of the agent or admin.",
            "phoneNumber": "Phone number of the agent or admin.",
        },
    },
    "agents": {
        "description": "An agent (team member) in the Dixa account.",
        "docs_url": "https://docs.dixa.io/openapi/dixa-api/v1/tag/Agents/",
        "columns": {
            "id": "Unique identifier for the agent.",
            "displayName": "Display name of the agent.",
            "email": "Email address of the agent.",
            "phoneNumber": "Phone number of the agent.",
            "roles": "Roles assigned to the agent.",
        },
    },
    "endusers": {
        "description": "An end user (customer) record in the Dixa account.",
        "docs_url": "https://docs.dixa.io/openapi/dixa-api/v1/tag/End-Users/",
        "columns": {
            "id": "Unique identifier for the end user.",
            "displayName": "Display name of the end user.",
            "email": "Email address of the end user.",
            "phoneNumber": "Phone number of the end user.",
            "createdAt": "Time at which the end user was created.",
        },
    },
    "queues": {
        "description": "A queue that conversations are routed into for handling by agents.",
        "docs_url": "https://docs.dixa.io/openapi/dixa-api/v1/tag/Queues/",
        "columns": {
            "id": "Unique identifier for the queue.",
            "name": "Name of the queue.",
            "isDefault": "Whether this is the account's default queue.",
        },
    },
    "tags": {
        "description": "A tag that can be applied to conversations to categorize them.",
        "docs_url": "https://docs.dixa.io/openapi/dixa-api/v1/tag/Tags/",
        "columns": {
            "id": "Unique identifier for the tag.",
            "name": "Name of the tag.",
            "state": "State of the tag (e.g. active, deactivated).",
        },
    },
    "custom_attributes": {
        "description": "A custom attribute definition for a contact or conversation in Dixa.",
        "docs_url": "https://docs.dixa.io/openapi/dixa-api/v1/custom-attributes/getcustom-attributes",
        "columns": {
            "id": "Unique identifier for the definition.",
            "entityType": "Type of record that uses the attribute, either Contact or Conversation.",
            "identifier": "Name that the API uses to identify the attribute.",
            "label": "Name that Dixa displays for the attribute.",
            "inputDefinition": "Definition of the input, including its type and options.",
            "description": "Description that the organization sets for the attribute.",
            "createdAt": "Time at which the definition was created.",
            "updatedAt": "Time at which the definition last changed.",
            "isRequired": "Whether the attribute requires a value.",
            "isArchived": "Whether the organization archived the attribute.",
            "isDeactivated": "Whether the organization deactivated the attribute.",
        },
    },
    "queue_members": {
        "description": "Membership of an agent or admin in a queue. One row per agent per queue.",
        "docs_url": "https://docs.dixa.io/openapi/dixa-api/v1/queues/getqueuesqueueidmembers",
        "columns": {
            "queue_id": "Identifier of the queue that the agent is a member of.",
            "agentId": "Identifier of the agent or admin.",
            "priority": "Priority of the agent in the queue.",
        },
    },
    "contact_endpoints": {
        "description": "An email address or phone number that the organization receives conversations on.",
        "docs_url": "https://docs.dixa.io/openapi/dixa-api/v1/contact-endpoints/getcontact-endpoints",
        "columns": {
            "id": "Identifier of the contact endpoint: its email address or phone number.",
            "_type": "Type of the contact endpoint, either EmailEndpoint or TelephonyEndpoint.",
            "name": "Name of the contact endpoint.",
            "address": "Email address of an email endpoint.",
            "senderOverride": "Email address that replaces the sender address on outbound email.",
            "number": "Phone number of a telephony endpoint.",
            "functionality": "Functions of a telephony endpoint: Sms, VoiceInbound or VoiceOutbound.",
        },
    },
    "agent_presence": {
        "description": "The presence status of each agent or admin at the time of the sync.",
        "docs_url": "https://docs.dixa.io/openapi/dixa-api/v1/agents/getagentspresence",
        "columns": {
            "userId": "Identifier of the agent or admin.",
            "requestTime": "Time at which Dixa read the presence status.",
            "lastSeen": "Time at which the agent or admin was last seen.",
            "presenceStatus": "Presence status of the agent or admin, either Away or Working.",
            "connectionStatus": "Connection status of the agent or admin, either Offline or Online.",
            "activeChannels": "Channels that the agent or admin is available on.",
        },
    },
    "business_hours_schedules": {
        "description": "A business hours schedule, with its regular hours and its exceptions such as holidays.",
        "docs_url": "https://docs.dixa.io/openapi/dixa-api/v1/business-hours/getbusiness-hoursschedulesscheduleiddefinition",
        "columns": {
            "id": "Unique identifier for the schedule.",
            "name": "Name of the schedule.",
            "timezone": "Time zone that the schedule uses.",
            "businessHours": "Regular business hours for each day of the week, with their open intervals.",
            "exceptions": "Exceptions to the regular hours, such as holidays, with their open intervals.",
        },
    },
}
