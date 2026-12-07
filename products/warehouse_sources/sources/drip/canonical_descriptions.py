"""Canonical, documentation-sourced descriptions for Drip endpoints and columns.

Sourced from the official Drip REST API reference (https://developer.drip.com/). Keyed by the
endpoint names in `settings.py` `DRIP_ENDPOINTS`, which match the `ExternalDataSchema.name` of a
synced Drip table. Columns absent here fall back to LLM enrichment.
"""

from products.warehouse_sources.sources.sdk import CanonicalDescriptions

CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "subscribers": {
        "description": "A person on a Drip account's email list, with their contact details and engagement state.",
        "docs_url": "https://developer.drip.com/#subscribers",
        "columns": {
            "id": "Unique identifier for the subscriber.",
            "status": "Subscription status (e.g. active, unsubscribed).",
            "email": "The subscriber's email address.",
            "first_name": "The subscriber's first name.",
            "last_name": "The subscriber's last name.",
            "time_zone": "The subscriber's time zone.",
            "ip_address": "IP address recorded for the subscriber.",
            "user_agent": "User agent string recorded for the subscriber.",
            "lifetime_value": "Total revenue attributed to the subscriber, in cents.",
            "custom_fields": "Custom field key-value pairs set on the subscriber.",
            "tags": "List of tags applied to the subscriber.",
            "created_at": "Time at which the subscriber was created.",
            "updated_at": "Time at which the subscriber was last updated.",
        },
    },
    "campaigns": {
        "description": "An email series (drip campaign) that subscribers are enrolled into.",
        "docs_url": "https://developer.drip.com/#campaigns",
        "columns": {
            "id": "Unique identifier for the campaign.",
            "name": "The campaign's name.",
            "status": "Campaign status (e.g. active, paused, draft).",
            "from_name": "Sender name used on the campaign's emails.",
            "from_email": "Sender email address used on the campaign's emails.",
            "subscriber_count": "Number of subscribers currently in the campaign.",
            "created_at": "Time at which the campaign was created.",
        },
    },
    "campaign_subscribers": {
        "description": "Membership of an email series campaign: one row per subscriber per campaign, across active, unsubscribed and removed statuses.",
        "docs_url": "https://developer.drip.com/#list-all-subscribers-to-a-campaign",
        "columns": {
            "campaign_id": "Identifier of the campaign the subscriber belongs to.",
            "campaign_subscription_status": "Subscription status the row was listed under: active, unsubscribed or removed.",
            "id": "Unique identifier for the subscriber.",
            "email": "The subscriber's email address.",
            "status": "The subscriber's account-level subscription status.",
            "created_at": "Time at which the subscriber was created.",
            "updated_at": "Time at which the subscriber was last updated.",
        },
    },
    "broadcasts": {
        "description": "A one-time email blast sent to a segment of subscribers.",
        "docs_url": "https://developer.drip.com/#broadcasts",
        "columns": {
            "id": "Unique identifier for the broadcast.",
            "name": "The broadcast's name.",
            "status": "Broadcast status (e.g. draft, scheduled, sent).",
            "subject": "Subject line of the broadcast email.",
            "from_name": "Sender name used on the broadcast.",
            "from_email": "Sender email address used on the broadcast.",
            "send_at": "Time the broadcast is scheduled to send or was sent.",
            "created_at": "Time at which the broadcast was created.",
        },
    },
    "workflows": {
        "description": "An automation workflow that moves subscribers through a series of triggers and actions.",
        "docs_url": "https://developer.drip.com/#workflows",
        "columns": {
            "id": "Unique identifier for the workflow.",
            "name": "The workflow's name.",
            "state": "Workflow state (e.g. active, paused, draft).",
            "created_at": "Time at which the workflow was created.",
        },
    },
    "forms": {
        "description": "A signup form used to capture new subscribers into the account.",
        "docs_url": "https://developer.drip.com/#forms",
        "columns": {
            "id": "Unique identifier for the form.",
            "name": "The form's name.",
            "status": "Form status (e.g. active, inactive).",
            "submission_count": "Number of submissions the form has received.",
            "conversion_count": "Number of submissions that converted to subscribers.",
            "created_at": "Time at which the form was created.",
        },
    },
    "goals": {
        "description": "A conversion goal that tracks when subscribers complete a defined action.",
        "docs_url": "https://developer.drip.com/#goals",
        "columns": {
            "id": "Unique identifier for the goal.",
            "name": "The goal's name.",
            "status": "Goal status (e.g. active, inactive).",
            "created_at": "Time at which the goal was created.",
        },
    },
    "tags": {
        "description": "Every tag used in the account. Tags are the labels Drip segmentation and automation trigger on.",
        "docs_url": "https://developer.drip.com/#list-all-tags-used-in-an-account",
        "columns": {
            "tag": "The tag, as applied to subscribers.",
        },
    },
    "custom_field_identifiers": {
        "description": "Every active custom field key used on subscriber records in the account.",
        "docs_url": "https://developer.drip.com/#list-all-custom-field-identifiers-used-in-an-account",
        "columns": {
            "identifier": "The custom field key, matching a key in a subscriber's custom_fields.",
        },
    },
    "event_actions": {
        "description": "Every custom event action name recorded in the account.",
        "docs_url": "https://developer.drip.com/#list-all-custom-events-actions-used-in-an-account",
        "columns": {
            "event_action": "The name of the custom event action, as recorded on subscriber events.",
        },
    },
    "workflow_triggers": {
        "description": "The triggers on each workflow, which define how subscribers enter it.",
        "docs_url": "https://developer.drip.com/#list-all-workflow-triggers",
        "columns": {
            "id": "Identifier of the trigger within its workflow.",
            "workflow_id": "Identifier of the workflow the trigger belongs to.",
            "type": "The node type, always trigger.",
            "trigger_type": "The automation trigger type, e.g. submitted_form or submitted_landing_page.",
            "provider": "The provider that fires the trigger, e.g. drip or leadpages.",
            "properties": "Properties that configure the trigger.",
            "actions_required": "Setup steps still needed before the trigger can fire.",
        },
    },
    "accounts": {
        "description": "Every Drip account the API token can access.",
        "docs_url": "https://developer.drip.com/#accounts",
        "columns": {
            "id": "Unique identifier for the account.",
            "name": "The account's name. Defaults to the account's website URL.",
            "url": "The account's website URL.",
            "default_from_name": "Default sender name used on the account's emails.",
            "default_from_email": "Default sender email address used on the account's emails.",
            "default_postal_address": "Default postal address used on the account's emails.",
            "primary_email": "The account owner's email address.",
            "enable_third_party_cookies": "Whether visitors are tracked across multiple domains.",
            "phone_number": "The account's primary contact number.",
            "created_at": "Time at which the account was created.",
            "href": "The REST API URL of the account record.",
        },
    },
}
