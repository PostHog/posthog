"""Canonical, documentation-sourced descriptions for Kommo API v4 endpoints and columns.

Sourced from the official Kommo developer reference (https://developers.kommo.com/reference).
Keyed by the endpoint names in `settings.py` `ENDPOINTS`, which match the `ExternalDataSchema.name`
of a synced Kommo table. Columns absent here fall back to LLM enrichment.
"""

from products.warehouse_sources.sources.sdk import CanonicalDescriptions

# Fields Kommo repeats across most entities, merged into each entry rather than restated.
_COMMON_COLUMNS = {
    "id": "Unique identifier of the entity within the Kommo account.",
    "account_id": "Identifier of the Kommo account the entity belongs to.",
    "created_at": "When the entity was created, as a Unix timestamp.",
    "updated_at": "When the entity was last changed, as a Unix timestamp.",
    "created_by": "Identifier of the user who created the entity. 0 when it was created by an integration.",
    "updated_by": "Identifier of the user who last changed the entity. 0 when it was changed by an integration.",
    "responsible_user_id": "Identifier of the user the entity is assigned to.",
    "group_id": "Identifier of the team the responsible user belongs to.",
    "custom_fields_values": "Custom field values as a list of {field_id, field_name, field_code, field_type, values}.",
    "_embedded": "Related records returned because of the `with` request parameter, such as linked contacts or tags.",
    "_links": "HAL links for the record, including its own API URL.",
}

_NOTE_COLUMNS = {
    **_COMMON_COLUMNS,
    "entity_id": "Identifier of the lead, contact, or company the note is attached to.",
    "note_type": "Kind of note, for example common, call_in, call_out, or attachment.",
    "params": "Note payload, whose keys depend on `note_type` (text, call duration, file metadata, and so on).",
    "is_pinned": "Whether the note is pinned to the top of the entity's feed.",
}

_TAG_COLUMNS = {
    "id": "Unique identifier of the tag.",
    "name": "Tag name as shown in the interface.",
    "color": "Tag color as a hex value, or null when the tag has no color set.",
}

_CUSTOM_FIELD_COLUMNS = {
    "id": "Unique identifier of the custom field.",
    "name": "Custom field name as shown in the interface.",
    "code": "Field code, used to address predefined fields through the API.",
    "sort": "Position of the field in the entity card.",
    "type": "Field type, for example text, numeric, select, multiselect, date, or price.",
    "entity_type": "Entity the field belongs to (leads, contacts, or companies).",
    "is_predefined": "Whether the field is one of Kommo's built-in fields.",
    "is_deletable": "Whether the field can be deleted.",
    "is_api_only": "Whether the field can only be changed through the API.",
    "group_id": "Identifier of the field group the field is shown in.",
    "enums": "Available values for select-style fields, each with an id, value, and sort order.",
    "required_statuses": "Pipeline stages that require this field to be filled in.",
    "hidden_statuses": "Pipeline stages that hide this field.",
    "currency": "Currency of the field, for monetary field types.",
    "account_id": "Identifier of the Kommo account the field belongs to.",
}

_FIELD_GROUP_COLUMNS = {
    "id": "Identifier of the field group. The predefined main group is `default` on every entity.",
    "name": "Field group name as shown in the entity card.",
    "sort": "Position of the group in the entity card.",
    "entity_type": "Entity the group belongs to (leads, contacts, or companies).",
    "is_predefined": "Whether the group is a built-in group. Built-in groups cannot be deleted.",
    "type": "Group type: custom_field_group for field groups, linked_group for product groups.",
    "fields": "Identifiers of the custom fields shown in the group.",
}

CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "Leads": {
        "description": "A sales opportunity moving through a Kommo pipeline, with its stage, price, and owner.",
        "docs_url": "https://developers.kommo.com/reference/leads-list",
        "columns": {
            **_COMMON_COLUMNS,
            "name": "Lead name.",
            "price": "Lead value in the account's currency.",
            "status_id": "Identifier of the pipeline stage the lead currently sits in.",
            "pipeline_id": "Identifier of the pipeline the lead belongs to.",
            "loss_reason_id": "Identifier of the loss reason, set when the lead was marked as lost.",
            "closed_at": "When the lead was closed as won or lost, as a Unix timestamp.",
            "closest_task_at": "Due date of the lead's nearest open task, as a Unix timestamp.",
            "is_deleted": "Whether the lead is in the recycle bin.",
            "score": "Lead score, when scoring is enabled for the account.",
            "labor_cost": "Time logged against the lead, in seconds.",
            "is_price_modified_by_robot": "Whether the lead price was last changed by a Salesbot.",
        },
    },
    "IncomingLeads": {
        "description": (
            "Leads waiting in the Incoming leads stage for a manager to accept or decline them. "
            "A lead leaves this list once it is accepted or declined."
        ),
        "docs_url": "https://developers.kommo.com/reference/incoming-leads-list",
        "columns": {
            "uid": "Unique identifier of the incoming lead.",
            "source_uid": "Identifier of the incoming lead source, generated by the integration.",
            "source_name": "Name of the incoming lead source.",
            "category": "Incoming lead category: sip, mail, chats, or forms.",
            "pipeline_id": "Identifier of the pipeline that holds the incoming lead.",
            "created_at": "When the incoming lead was created, as a Unix timestamp.",
            "metadata": "Category-specific details, such as form name and page, call phone and duration, or chat origin.",
            "account_id": "Identifier of the Kommo account the incoming lead belongs to.",
            "_embedded": "The contact, company, and lead linked to the incoming lead, by identifier.",
            "_links": "HAL links for the record, including its own API URL.",
        },
    },
    "Contacts": {
        "description": "A person in the Kommo account, linked to the leads and companies they belong to.",
        "docs_url": "https://developers.kommo.com/reference/contacts-list",
        "columns": {
            **_COMMON_COLUMNS,
            "name": "Full contact name.",
            "first_name": "Contact's first name.",
            "last_name": "Contact's last name.",
            "closest_task_at": "Due date of the contact's nearest open task, as a Unix timestamp.",
            "is_deleted": "Whether the contact is in the recycle bin.",
        },
    },
    "Companies": {
        "description": "An organization in the Kommo account, linked to its contacts and leads.",
        "docs_url": "https://developers.kommo.com/reference/companies-list",
        "columns": {
            **_COMMON_COLUMNS,
            "name": "Company name.",
            "closest_task_at": "Due date of the company's nearest open task, as a Unix timestamp.",
            "is_deleted": "Whether the company is in the recycle bin.",
        },
    },
    "LeadNotes": {
        "description": "Notes and logged interactions attached to leads, including calls and system messages.",
        "docs_url": "https://developers.kommo.com/reference/notes-list-entity",
        "columns": _NOTE_COLUMNS,
    },
    "ContactNotes": {
        "description": "Notes and logged interactions attached to contacts.",
        "docs_url": "https://developers.kommo.com/reference/notes-list-entity",
        "columns": _NOTE_COLUMNS,
    },
    "CompanyNotes": {
        "description": "Notes and logged interactions attached to companies.",
        "docs_url": "https://developers.kommo.com/reference/notes-list-entity",
        "columns": _NOTE_COLUMNS,
    },
    "Tasks": {
        "description": "A to-do assigned to a user against a lead, contact, or company.",
        "docs_url": "https://developers.kommo.com/reference/tasks-list",
        "columns": {
            **_COMMON_COLUMNS,
            "entity_id": "Identifier of the lead, contact, or company the task is attached to.",
            "entity_type": "Type of entity the task is attached to (leads, contacts, or companies).",
            "task_type_id": "Identifier of the task type, for example call or meeting.",
            "text": "Task description.",
            "duration": "Planned duration of the task, in seconds.",
            "is_completed": "Whether the task has been completed.",
            "result": "Result recorded when the task was completed.",
            "complete_till": "Deadline for the task, as a Unix timestamp.",
        },
    },
    "Events": {
        "description": "The account's change feed: stage moves, field edits, and other recorded actions.",
        "docs_url": "https://developers.kommo.com/reference/events-list",
        "columns": {
            "id": "Unique identifier of the event.",
            "type": "Event type, for example lead_status_changed or sale_field_changed.",
            "entity_id": "Identifier of the entity the event happened to.",
            "entity_type": "Type of the entity the event happened to (lead, contact, company, task, or a catalog).",
            "created_by": "Identifier of the user who triggered the event. 0 when it was an integration.",
            "created_at": "When the event happened, as a Unix timestamp.",
            "value_before": "The changed values as they were before the event.",
            "value_after": "The changed values as they were after the event.",
            "account_id": "Identifier of the Kommo account the event belongs to.",
        },
    },
    "Pipelines": {
        "description": "A lead pipeline, with its stages returned under `_embedded.statuses`.",
        "docs_url": "https://developers.kommo.com/reference/pipelines-list",
        "columns": {
            "id": "Unique identifier of the pipeline.",
            "name": "Pipeline name.",
            "sort": "Position of the pipeline in the interface.",
            "is_main": "Whether this is the account's main pipeline.",
            "is_unsorted_on": "Whether the Incoming leads stage is enabled for this pipeline.",
            "is_archive": "Whether the pipeline is archived.",
            "account_id": "Identifier of the Kommo account the pipeline belongs to.",
            "_embedded": "Pipeline stages, each with id, name, sort, color, and type.",
        },
    },
    "Users": {
        "description": "A user of the Kommo account, with their access rights. Requires an admin token.",
        "docs_url": "https://developers.kommo.com/reference/users-list",
        "columns": {
            "id": "Unique identifier of the user.",
            "name": "User's full name.",
            "email": "User's email address, which is also their login.",
            "lang": "Interface language of the user.",
            "rights": "Per-entity access rights plus admin, active, and free-seat flags.",
            "_embedded": "Role and team returned because of the `with` request parameter.",
        },
    },
    "Catalogs": {
        "description": "A Kommo list (catalog), such as a product or supplier list.",
        "docs_url": "https://developers.kommo.com/reference/get-lists",
        "columns": {
            "id": "Unique identifier of the list.",
            "name": "List name.",
            "created_by": "Identifier of the user who created the list.",
            "updated_by": "Identifier of the user who last changed the list.",
            "created_at": "When the list was created, as a Unix timestamp.",
            "updated_at": "When the list was last changed, as a Unix timestamp.",
            "sort": "Position of the list in the interface.",
            "type": "List type, for example regular, products, or invoices.",
            "can_add_elements": "Whether elements can be added to the list.",
            "can_show_in_cards": "Whether the list can be shown in entity cards.",
            "can_link_multiple": "Whether several elements of the list can be linked to one entity.",
            "can_be_deleted": "Whether the list can be deleted.",
            "account_id": "Identifier of the Kommo account the list belongs to.",
        },
    },
    "CatalogElements": {
        "description": "An element of a Kommo list (catalog), such as a product in a product list.",
        "docs_url": "https://developers.kommo.com/reference/get-list-elements",
        "columns": {
            "id": "Unique identifier of the list element.",
            "catalog_id": "Identifier of the list the element belongs to.",
            "name": "Element name.",
            "created_by": "Identifier of the user who created the element.",
            "updated_by": "Identifier of the user who last changed the element.",
            "created_at": "When the element was created, as a Unix timestamp.",
            "updated_at": "When the element was last changed, as a Unix timestamp.",
            "is_deleted": "Whether the element is deleted.",
            "custom_fields_values": "Custom field values as a list of {field_id, field_name, field_code, field_type, values}.",
            "account_id": "Identifier of the Kommo account the element belongs to.",
        },
    },
    "CatalogCustomFields": {
        "description": "Custom field definitions available on the elements of a Kommo list (catalog).",
        "docs_url": "https://developers.kommo.com/reference/custom-fields-list-of-list",
        "columns": {
            **_CUSTOM_FIELD_COLUMNS,
            "catalog_id": "Identifier of the list the field belongs to.",
            "entity_type": "Entity the field belongs to. Always catalogs for list fields.",
            "remind": "Reminder setting for birthday fields: never, day, week, or month before the date.",
        },
    },
    "LeadCustomFields": {
        "description": "Custom field definitions available on leads.",
        "docs_url": "https://developers.kommo.com/reference/custom-field-by-entity",
        "columns": _CUSTOM_FIELD_COLUMNS,
    },
    "ContactCustomFields": {
        "description": "Custom field definitions available on contacts.",
        "docs_url": "https://developers.kommo.com/reference/custom-field-by-entity",
        "columns": _CUSTOM_FIELD_COLUMNS,
    },
    "CompanyCustomFields": {
        "description": "Custom field definitions available on companies.",
        "docs_url": "https://developers.kommo.com/reference/custom-field-by-entity",
        "columns": _CUSTOM_FIELD_COLUMNS,
    },
    "LeadCustomFieldGroups": {
        "description": "Groups that organize the custom fields of leads into tabs of the lead card.",
        "docs_url": "https://developers.kommo.com/reference/list-of-entity-field-groups",
        "columns": _FIELD_GROUP_COLUMNS,
    },
    "ContactCustomFieldGroups": {
        "description": "Groups that organize the custom fields of contacts into tabs of the contact card.",
        "docs_url": "https://developers.kommo.com/reference/list-of-entity-field-groups",
        "columns": _FIELD_GROUP_COLUMNS,
    },
    "CompanyCustomFieldGroups": {
        "description": "Groups that organize the custom fields of companies into tabs of the company card.",
        "docs_url": "https://developers.kommo.com/reference/list-of-entity-field-groups",
        "columns": _FIELD_GROUP_COLUMNS,
    },
    "LeadTags": {
        "description": "Tags that can be applied to leads.",
        "docs_url": "https://developers.kommo.com/reference/list-of-entity-tags",
        "columns": _TAG_COLUMNS,
    },
    "ContactTags": {
        "description": "Tags that can be applied to contacts.",
        "docs_url": "https://developers.kommo.com/reference/list-of-entity-tags",
        "columns": _TAG_COLUMNS,
    },
    "CompanyTags": {
        "description": "Tags that can be applied to companies.",
        "docs_url": "https://developers.kommo.com/reference/list-of-entity-tags",
        "columns": _TAG_COLUMNS,
    },
    "Conversations": {
        "description": "Chat conversations in the account, each linked to a contact and optionally a lead.",
        "docs_url": "https://developers.kommo.com/reference/get-talks",
        "columns": {
            "talk_id": "Unique identifier of the conversation.",
            "created_at": "When the conversation started, as a Unix timestamp.",
            "updated_at": "When the conversation was last changed, as a Unix timestamp.",
            "rate": "Rating of the conversation given through the NPS bot.",
            "contact_id": "Identifier of the contact the conversation belongs to.",
            "chat_id": "Identifier of the chat the conversation happens in.",
            "entity_id": "Identifier of the lead linked to the conversation, or null.",
            "entity_type": "Type of the linked entity (`lead`), or null.",
            "status": "Conversation status: in_work, closed, nps_scheduled, nps_in_progress, or with_error.",
            "is_in_work": "Whether the conversation is open.",
            "is_read": "Whether the conversation has been read.",
            "origin": "Channel the conversation came from, for example telegram.",
            "source_id": "Identifier of the source the conversation came from, or null.",
            "account_id": _COMMON_COLUMNS["account_id"],
            "_embedded": "The linked contact and lead, each as a list with at most one {id} object.",
            "_links": _COMMON_COLUMNS["_links"],
        },
    },
    "Salesbots": {
        "description": "Salesbot automations configured in the account.",
        "docs_url": "https://developers.kommo.com/reference/salesbots-list",
        "columns": {
            "id": "Unique identifier of the Salesbot.",
            "name": "Salesbot name.",
            "type_functionality": "What the Salesbot does: regular, greeting, marketing, or nps.",
            "is_visual_editor": "Whether the Salesbot is built in the visual editor (true) or the code editor (false).",
            "settings": "Salesbot settings, including `active`, whether the Salesbot is turned on.",
            "_links": _COMMON_COLUMNS["_links"],
        },
    },
    "ChatTemplates": {
        "description": "Message templates for chat channels, including WhatsApp templates and their review status.",
        "docs_url": "https://developers.kommo.com/reference/get-templates",
        "columns": {
            "id": "Unique identifier of the template.",
            "account_id": _COMMON_COLUMNS["account_id"],
            "name": "Template name.",
            "content": "Template body, the message sent to the customer.",
            "created_at": "When the template was added, as a Unix timestamp.",
            "updated_at": "When the template was last changed, as a Unix timestamp.",
            "buttons": "Buttons of the template, each with a type (inline or url), text, and url.",
            "attachment": "File attached to the template, or null.",
            "is_editable": "Whether users can edit the template in the Kommo interface.",
            "external_id": "Identifier of the template in an external system.",
            "type": "Template type.",
            "review_status": "WhatsApp review status: approved, review, paused, or rejected.",
            "is_on_review": "Whether the WhatsApp template is in review.",
            "waba_category": "WhatsApp template category: UTILITY, AUTHENTICATION, or MARKETING.",
            "waba_language": "Language of the WhatsApp template.",
            "waba_header": "Header of the WhatsApp template.",
            "waba_header_type": "Header type of the WhatsApp template: text or media.",
            "waba_footer": "Footer of the WhatsApp template.",
            "waba_examples": "Example values for the placeholders in the WhatsApp template.",
            "_embedded": "WhatsApp review records of the template, each with a source, status, and reject reason.",
            "_links": _COMMON_COLUMNS["_links"],
        },
    },
    "EventTypes": {
        "description": "Lookup of the event types that the Events table uses in its `type` column.",
        "docs_url": "https://developers.kommo.com/reference/get-events-types",
        "columns": {
            "key": "Event type code, as it appears in the `type` column of Events.",
            "type": "Numeric identifier of the event type.",
            "lang": "Name of the event type in English.",
        },
    },
}
