"""Canonical, documentation-sourced descriptions for Freshsales endpoints and columns.

Sourced from the official Freshsales (Freshworks CRM) API reference
(https://developers.freshworks.com/crm/api/). Keyed by the endpoint names in `settings.py`
`FRESHSALES_ENDPOINTS`, which match the `ExternalDataSchema.name` of a synced Freshsales table.
Some endpoints share an underlying resource but differ by filter (e.g. open_tasks vs completed_tasks).
Columns absent here fall back to LLM enrichment.
"""

from products.warehouse_sources.sources.sdk import CanonicalDescriptions

# Fields shared by most Freshsales objects; merged into each entry so we don't repeat them.
_COMMON_COLUMNS = {
    "id": "Unique identifier for the object.",
    "created_at": "Time at which the object was created.",
    "updated_at": "Time at which the object was last updated.",
}


def _columns(**overrides: str) -> dict[str, str]:
    return {**_COMMON_COLUMNS, **overrides}


_TASK_COLUMNS = _columns(
    title="Title of the task.",
    description="Description of the task.",
    due_date="Date and time the task is due.",
    status="Status of the task (0=open, 1=completed).",
    owner_id="ID of the user who owns the task.",
    targetable_id="ID of the record the task is associated with.",
    targetable_type="Type of the record the task is associated with (e.g. Contact, Deal).",
    outcome_id="ID of the recorded outcome of the task.",
)

_APPOINTMENT_COLUMNS = _columns(
    title="Title of the appointment.",
    description="Description of the appointment.",
    location="Location of the appointment.",
    from_date="Start date and time of the appointment.",
    end_date="End date and time of the appointment.",
    creater_id="ID of the user who created the appointment.",
    targetable_id="ID of the record the appointment is associated with.",
    targetable_type="Type of the record the appointment is associated with.",
    is_allday="Whether the appointment lasts all day.",
    time_zone="Time zone of the appointment.",
)


CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "contacts": {
        "description": "A person tracked in the CRM as a potential or existing customer.",
        "docs_url": "https://developers.freshworks.com/crm/api/#contacts",
        "columns": _columns(
            first_name="The contact's first name.",
            last_name="The contact's last name.",
            display_name="The contact's display name.",
            email="The contact's primary email address.",
            mobile_number="The contact's mobile number.",
            work_number="The contact's work phone number.",
            job_title="The contact's job title.",
            owner_id="ID of the user who owns the contact.",
            sales_account_id="ID of the account the contact belongs to.",
            lead_score="Lead score assigned to the contact.",
            last_contacted="Time the contact was last contacted.",
            city="City of the contact.",
            country="Country of the contact.",
        ),
    },
    "sales_accounts": {
        "description": "A company or organization tracked in the CRM.",
        "docs_url": "https://developers.freshworks.com/crm/api/#accounts",
        "columns": _columns(
            name="The account's name.",
            website="The account's website URL.",
            phone="The account's phone number.",
            industry_type_id="ID of the account's industry type.",
            owner_id="ID of the user who owns the account.",
            number_of_employees="Number of employees at the account.",
            annual_revenue="Annual revenue of the account.",
            city="City of the account.",
            country="Country of the account.",
        ),
    },
    "deals": {
        "description": "A sales opportunity tracked through the CRM's pipeline stages.",
        "docs_url": "https://developers.freshworks.com/crm/api/#deals",
        "columns": _columns(
            name="The deal's name.",
            amount="Monetary value of the deal.",
            currency_id="ID of the currency the deal amount is in.",
            deal_stage_id="ID of the pipeline stage the deal is in.",
            deal_pipeline_id="ID of the pipeline the deal belongs to.",
            owner_id="ID of the user who owns the deal.",
            sales_account_id="ID of the account the deal is associated with.",
            probability="Probability the deal will be won, as a percentage.",
            expected_close="Expected close date of the deal.",
            closed_date="Date the deal was closed.",
            stage_updated_time="Time the deal's stage was last updated.",
        ),
    },
    "leads": {
        "description": "An unqualified prospect not yet converted to a contact (legacy lead-based accounts).",
        "docs_url": "https://developers.freshworks.com/crm/api/#leads",
        "columns": _columns(
            first_name="The lead's first name.",
            last_name="The lead's last name.",
            display_name="The lead's display name.",
            email="The lead's email address.",
            mobile_number="The lead's mobile number.",
            company="Company details associated with the lead.",
            owner_id="ID of the user who owns the lead.",
            lead_score="Lead score assigned to the lead.",
            job_title="The lead's job title.",
        ),
    },
    "sales_activities": {
        "description": "A logged sales activity (call, email, meeting) recorded against a record.",
        "docs_url": "https://developers.freshworks.com/crm/api/#sales-activities",
        "columns": _columns(
            title="Title of the sales activity.",
            notes="Notes recorded for the activity.",
            sales_activity_type_id="ID of the activity type.",
            owner_id="ID of the user who owns the activity.",
            targetable_id="ID of the record the activity is associated with.",
            targetable_type="Type of the record the activity is associated with.",
            start_date="Start date and time of the activity.",
            end_date="End date and time of the activity.",
            location="Location of the activity.",
        ),
    },
    "open_tasks": {
        "description": "A task that is still open (incomplete).",
        "docs_url": "https://developers.freshworks.com/crm/api/#tasks",
        "columns": _TASK_COLUMNS,
    },
    "completed_tasks": {
        "description": "A task that has been completed.",
        "docs_url": "https://developers.freshworks.com/crm/api/#tasks",
        "columns": _TASK_COLUMNS,
    },
    "past_appointments": {
        "description": "An appointment whose scheduled time is in the past.",
        "docs_url": "https://developers.freshworks.com/crm/api/#appointments",
        "columns": _APPOINTMENT_COLUMNS,
    },
    "upcoming_appointments": {
        "description": "An appointment scheduled for the future.",
        "docs_url": "https://developers.freshworks.com/crm/api/#appointments",
        "columns": _APPOINTMENT_COLUMNS,
    },
    "owners": {
        "description": "A user in the Freshsales portal. Resolves the owner_id carried on contacts, accounts, deals, tasks and sales activities.",
        "docs_url": "https://developers.freshworks.com/crm/api/#admin_configuration",
        "columns": {
            "id": "Unique identifier for the user.",
            "display_name": "Display name of the user.",
            "email": "Email address of the user.",
        },
    },
    "deal_stages": {
        "description": "A stage in a deal pipeline. Resolves the deal_stage_id carried on deals.",
        "docs_url": "https://developers.freshworks.com/crm/api/#admin_configuration",
        "columns": {
            "id": "Unique identifier for the deal stage.",
            "name": "Name of the deal stage.",
            "deal_pipeline_id": "ID of the pipeline the stage belongs to.",
        },
    },
    "deal_pipelines": {
        "description": "A deal pipeline configured in the portal. Resolves the deal_pipeline_id carried on deals.",
        "docs_url": "https://developers.freshworks.com/crm/api/#admin_configuration",
        "columns": {
            "id": "Unique identifier for the deal pipeline.",
            "name": "Name of the deal pipeline.",
        },
    },
    "lifecycle_stages": {
        "description": "A lifecycle stage configured in the portal. Resolves the lifecycle_stage_id carried on contacts and accounts.",
        "docs_url": "https://developers.freshworks.com/crm/api/#admin_configuration",
        "columns": {
            "id": "Unique identifier for the lifecycle stage.",
            "name": "Name of the lifecycle stage.",
            "contact_statuses": "Contact statuses that belong to the lifecycle stage.",
        },
    },
    "contact_statuses": {
        "description": "A contact status configured in the portal. Resolves the contact_status_id carried on contacts.",
        "docs_url": "https://developers.freshworks.com/crm/api/#admin_configuration",
        "columns": {
            "id": "Unique identifier for the contact status.",
            "name": "Name of the contact status.",
        },
    },
    "territories": {
        "description": "A sales territory configured in the portal. Resolves the territory_id carried on contacts, accounts and deals.",
        "docs_url": "https://developers.freshworks.com/crm/api/#admin_configuration",
        "columns": {
            "id": "Unique identifier for the territory.",
            "name": "Name of the territory.",
        },
    },
    "lead_sources": {
        "description": "A lead source configured in the portal. Resolves the lead_source_id carried on contacts and deals.",
        "docs_url": "https://developers.freshworks.com/crm/api/#admin_configuration",
        "columns": {
            "id": "Unique identifier for the lead source.",
            "name": "Name of the lead source.",
        },
    },
    "sales_activity_types": {
        "description": "A sales activity type configured in the portal. Resolves the sales_activity_type_id carried on sales activities.",
        "docs_url": "https://developers.freshworks.com/crm/api/#admin_configuration",
        "columns": {
            "id": "Unique identifier for the sales activity type.",
            "name": "Name of the sales activity type.",
        },
    },
    "sales_activity_outcomes": {
        "description": "An outcome that can be recorded on a sales activity. Resolves the sales_activity_outcome_id carried on sales activities.",
        "docs_url": "https://developers.freshworks.com/crm/api/#admin_configuration",
        "columns": {
            "id": "Unique identifier for the sales activity outcome.",
            "name": "Name of the sales activity outcome.",
        },
    },
    "lists": {
        "description": "A marketing list of contacts.",
        "docs_url": "https://developers.freshworks.com/crm/api/#marketing_lists",
        "columns": {
            "id": "Unique identifier for the marketing list.",
            "name": "Name of the marketing list.",
        },
    },
    "list_contacts": {
        "description": "Membership of contacts in marketing lists. One row per contact per list, with the contact's details.",
        "docs_url": "https://developers.freshworks.com/crm/api/#marketing_lists",
        "columns": _columns(
            id="Unique identifier for the contact.",
            list_id="ID of the marketing list the contact belongs to.",
            first_name="The contact's first name.",
            last_name="The contact's last name.",
            display_name="The contact's display name.",
            email="The contact's primary email address.",
        ),
    },
    "contact_activities": {
        "description": "The activity timeline of each contact: stage changes, notes, calls, emails, appointments and other events on the contact or its linked records. Not synced by default, because it makes one request per contact.",
        "docs_url": "https://developers.freshworks.com/crm/api/#contacts",
        "columns": {
            "contact_id": "ID of the contact whose timeline the activity is on.",
            "composite_id": "Identifier of the activity, combining its ID and action type.",
            "action_type": "Type of the activity, e.g. STAGE_CHANGE or APPOINTMENT_CREATED.",
            "action_data": "Details of the activity. The keys depend on action_type.",
            "created_at": "When the activity happened.",
            "user_activity": "Whether a user performed the activity.",
            "user_id": "ID of the user who performed the activity.",
            "targetable_type": "Type of the record the activity is on, e.g. Contact or Deal.",
            "targetable_id": "ID of the record the activity is on.",
            "targetable_name": "Name of the record the activity is on.",
            "actionable_type": "Type of the record the activity created, e.g. Appointment.",
            "actionable_id": "ID of the record the activity created.",
        },
    },
}
