"""Canonical, documentation-sourced descriptions for ServiceNow streams and columns.

Sourced from the official ServiceNow product documentation for the ITSM tables exposed via the
Table API (https://docs.servicenow.com/). Keyed by the friendly stream names in `settings.py`
`SERVICENOW_ENDPOINTS`, which match the `ExternalDataSchema.name` of a synced ServiceNow table.
Each maps to a canonical ServiceNow table (e.g. `incidents` -> `incident`). Columns absent here
fall back to LLM enrichment.
"""

from products.warehouse_sources.sources.sdk import CanonicalDescriptions

# Audit and base-task fields present on every ServiceNow record; merged into each entry.
_COMMON_COLUMNS = {
    "sys_id": "Unique 32-character identifier for the record.",
    "sys_created_on": "Date and time the record was created.",
    "sys_created_by": "User who created the record.",
    "sys_updated_on": "Date and time the record was last updated.",
    "sys_updated_by": "User who last updated the record.",
    "sys_mod_count": "Number of times the record has been updated.",
}

# Fields common to all task-derived tables (incident, problem, change_request, sc_task, etc.).
_TASK_COLUMNS = {
    "number": "Human-readable reference number for the record (e.g. INC0010001).",
    "short_description": "Brief summary of the record.",
    "description": "Detailed description of the record.",
    "state": "Current state of the record (e.g. New, In Progress, Closed).",
    "priority": "Priority of the record.",
    "urgency": "Urgency of the record.",
    "impact": "Impact of the record.",
    "assigned_to": "User the record is assigned to.",
    "assignment_group": "Group the record is assigned to.",
    "opened_by": "User who opened the record.",
    "opened_at": "Date and time the record was opened.",
    "closed_by": "User who closed the record.",
    "closed_at": "Date and time the record was closed.",
}


def _task_columns(**overrides: str) -> dict[str, str]:
    return {**_COMMON_COLUMNS, **_TASK_COLUMNS, **overrides}


def _columns(**overrides: str) -> dict[str, str]:
    return {**_COMMON_COLUMNS, **overrides}


CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "incidents": {
        "description": "An unplanned interruption or reduction in quality of an IT service (ServiceNow `incident` table).",
        "docs_url": "https://docs.servicenow.com/bundle/utah-it-service-management/page/product/incident-management/concept/c_IncidentManagement.html",
        "columns": _task_columns(
            caller_id="User who reported the incident.",
            category="Category of the incident.",
            subcategory="Subcategory of the incident.",
            severity="Severity of the incident.",
            resolved_at="Date and time the incident was resolved.",
            resolved_by="User who resolved the incident.",
            close_code="Resolution code applied when closing the incident.",
            close_notes="Notes recorded when the incident was closed.",
            cmdb_ci="Configuration item affected by the incident.",
        ),
    },
    "problems": {
        "description": "The underlying cause of one or more incidents (ServiceNow `problem` table).",
        "docs_url": "https://docs.servicenow.com/bundle/utah-it-service-management/page/product/problem-management/concept/c_ProblemManagement.html",
        "columns": _task_columns(
            category="Category of the problem.",
            known_error="Whether the problem is a known error.",
            workaround="Documented workaround for the problem.",
            cause_notes="Notes describing the root cause of the problem.",
            cmdb_ci="Configuration item affected by the problem.",
        ),
    },
    "change_requests": {
        "description": "A request to add, modify, or remove anything that could affect IT services (ServiceNow `change_request` table).",
        "docs_url": "https://docs.servicenow.com/bundle/utah-it-service-management/page/product/change-management/concept/c_ITILChangeManagement.html",
        "columns": _task_columns(
            type="Type of change (e.g. standard, normal, emergency).",
            risk="Assessed risk of the change.",
            category="Category of the change.",
            start_date="Planned start date of the change.",
            end_date="Planned end date of the change.",
            requested_by="User who requested the change.",
            cmdb_ci="Configuration item affected by the change.",
            approval="Approval status of the change.",
        ),
    },
    "change_tasks": {
        "description": "A task carried out as part of a change request (ServiceNow `change_task` table).",
        "docs_url": "https://docs.servicenow.com/bundle/utah-it-service-management/page/product/change-management/concept/c_ChangeTasks.html",
        "columns": _task_columns(
            change_request="The change request this task belongs to.",
            change_task_type="Type of change task.",
            planned_start_date="Planned start date of the task.",
            planned_end_date="Planned end date of the task.",
        ),
    },
    "tasks": {
        "description": "The base task record that all task-based tables extend (ServiceNow `task` table).",
        "docs_url": "https://docs.servicenow.com/bundle/utah-platform-administration/page/administer/task-tables/concept/c_TaskTables.html",
        "columns": _task_columns(),
    },
    "catalog_requests": {
        "description": "A request for one or more catalog items, submitted through the service catalog (ServiceNow `sc_request` table).",
        "docs_url": "https://docs.servicenow.com/bundle/utah-servicenow-platform/page/product/service-catalog-management/concept/c_RequestManagement.html",
        "columns": _task_columns(
            requested_for="User the request was submitted for.",
            request_state="State of the overall request.",
            approval="Approval status of the request.",
            price="Total price of the request.",
        ),
    },
    "requested_items": {
        "description": "An individual catalog item within a catalog request (ServiceNow `sc_req_item` table).",
        "docs_url": "https://docs.servicenow.com/bundle/utah-servicenow-platform/page/product/service-catalog-management/concept/c_RequestedItems.html",
        "columns": _task_columns(
            request="The parent catalog request this item belongs to.",
            cat_item="The catalog item that was requested.",
            quantity="Quantity of the item requested.",
            price="Unit price of the requested item.",
            stage="Fulfillment stage of the requested item.",
        ),
    },
    "catalog_tasks": {
        "description": "A fulfillment task for a requested catalog item (ServiceNow `sc_task` table).",
        "docs_url": "https://docs.servicenow.com/bundle/utah-servicenow-platform/page/product/service-catalog-management/concept/c_CatalogTask.html",
        "columns": _task_columns(
            request="The catalog request this task belongs to.",
            request_item="The requested item this task fulfills.",
        ),
    },
    "users": {
        "description": "A user account in the ServiceNow instance (ServiceNow `sys_user` table).",
        "docs_url": "https://docs.servicenow.com/bundle/utah-platform-administration/page/administer/users-and-groups/concept/c_UserAdministration.html",
        "columns": _columns(
            user_name="The user's login name.",
            name="The user's full name.",
            first_name="The user's first name.",
            last_name="The user's last name.",
            email="The user's email address.",
            active="Whether the user account is active.",
            title="The user's job title.",
            department="The user's department.",
            manager="The user's manager.",
            phone="The user's phone number.",
            location="The user's location.",
        ),
    },
    "user_groups": {
        "description": "A group of users, used for assignment and notifications (ServiceNow `sys_user_group` table).",
        "docs_url": "https://docs.servicenow.com/bundle/utah-platform-administration/page/administer/users-and-groups/concept/c_Groups.html",
        "columns": _columns(
            name="Name of the group.",
            description="Description of the group.",
            active="Whether the group is active.",
            manager="User who manages the group.",
            parent="Parent group, if part of a hierarchy.",
            type="Type of the group.",
            email="Email address associated with the group.",
        ),
    },
    "configuration_items": {
        "description": "A configuration item (CI) in the CMDB representing a managed asset or service (ServiceNow `cmdb_ci` table).",
        "docs_url": "https://docs.servicenow.com/bundle/utah-servicenow-platform/page/product/configuration-management/concept/c_ConfigurationManagementCMDB.html",
        "columns": _columns(
            name="Name of the configuration item.",
            asset_tag="Asset tag of the configuration item.",
            serial_number="Serial number of the configuration item.",
            model_id="Model of the configuration item.",
            manufacturer="Manufacturer of the configuration item.",
            install_status="Installation status of the configuration item.",
            assigned_to="User the configuration item is assigned to.",
            location="Location of the configuration item.",
            category="Category of the configuration item.",
            operational_status="Operational status of the configuration item.",
        ),
    },
    "knowledge_articles": {
        "description": "A knowledge base article (ServiceNow `kb_knowledge` table).",
        "docs_url": "https://docs.servicenow.com/bundle/utah-servicenow-platform/page/product/knowledge-management/concept/c_KnowledgeManagement.html",
        "columns": _columns(
            number="Reference number of the article.",
            short_description="Title or short description of the article.",
            text="Body text of the article.",
            kb_knowledge_base="The knowledge base the article belongs to.",
            kb_category="Category of the article.",
            workflow_state="Workflow state of the article (e.g. draft, published).",
            author="Author of the article.",
            published="Date the article was published.",
            valid_to="Date the article expires.",
        ),
    },
    "assets": {
        "description": "An asset tracked in asset management (ServiceNow `alm_asset` table).",
        "docs_url": "https://docs.servicenow.com/bundle/utah-it-asset-management/page/product/asset-management/concept/c_AssetManagement.html",
        "columns": _columns(
            asset_tag="Asset tag of the asset.",
            display_name="Display name of the asset.",
            serial_number="Serial number of the asset.",
            model="Model of the asset.",
            model_category="Model category of the asset.",
            install_status="Installation status of the asset.",
            assigned_to="User the asset is assigned to.",
            cost="Cost of the asset.",
            quantity="Quantity of the asset.",
            location="Location of the asset.",
        ),
    },
    "task_slas": {
        "description": "An SLA attached to a task, with its stage and timings (ServiceNow `task_sla` table).",
        "docs_url": "https://www.servicenow.com/docs/r/zurich/it-service-management/service-level-management/r_TaskSLATable.html",
        "columns": _columns(
            task="Task the SLA is attached to.",
            sla="SLA definition that this record measures.",
            stage="Stage of the SLA (In progress, Cancelled, Paused or Completed).",
            start_time="Date and time the SLA started.",
            end_time="Date and time the SLA stopped.",
            planned_end_time="Breach time of the SLA, adjusted for the pause duration.",
            original_breach_time="Breach time calculated when the SLA was first attached.",
            percentage="Actual elapsed percentage of the SLA, less the pause duration.",
            business_percentage="Elapsed percentage of the SLA within the schedule, less the pause duration.",
            time_left="Actual time left before the SLA breaches.",
            business_time_left="Time left within the schedule before the SLA breaches.",
            has_breached="Whether the SLA has breached.",
        ),
    },
    "metric_instances": {
        "description": "One recorded instance of a metric for a record, such as the time an incident spent in a state (ServiceNow `metric_instance` table).",
        "docs_url": "https://www.servicenow.com/docs/r/platform-administration/c_MetricInstance.html",
        "columns": _columns(
            definition="Metric definition that this instance was gathered for.",
            id="Record that the metric was gathered for, such as an incident.",
            duration="Time duration of a field value duration metric.",
        ),
    },
    "choices": {
        "description": "Labels and translations for the options of choice fields, such as incident state or priority (ServiceNow `sys_choice` table).",
        "docs_url": "https://www.servicenow.com/docs/r/7LhbZn3yz3Q58qhjZoU9iQ/sMi0DDDxrZWOPH4WDRIIww",
        "columns": _columns(
            name="Table that the choice applies to.",
            element="Field that the choice applies to.",
            language="BCP 47 code of the language of the choice.",
            value="Stored value of the choice, the same in every language.",
            label="Label of the choice in this language.",
            sequence="Number that sets the display order of the choice.",
        ),
    },
    "service_offerings": {
        "description": "An offering of a service from the service portfolio, referenced by incidents and change requests (ServiceNow `service_offering` table).",
        "docs_url": "https://www.servicenow.com/docs/r/MlbQAgTiiiMOLOw9T36wJg/c2lHegE0bXtcpy2WSy_nog",
        "columns": _columns(
            name="Name of the service offering.",
        ),
    },
    "services": {
        "description": "A service from the CMDB, such as a business service or a technology management service, referenced by incidents and changes (ServiceNow `cmdb_ci_service` table).",
        "docs_url": "https://www.servicenow.com/docs/r/australia/servicenow-platform/common-service-data-model-csdm/sell-consume-domain.html",
        "columns": _columns(
            name="Name of the service.",
            service_classification="Type of the service, such as Business Service or Technical Service.",
            sys_class_name="CMDB class of the record, such as `cmdb_ci_service_business` or `cmdb_ci_service_technical`.",
        ),
    },
    "group_members": {
        "description": "One membership of a user in a group, the many-to-many join between users and groups (ServiceNow `sys_user_grmember` table).",
        "docs_url": "https://www.servicenow.com/docs/r/australia/now-intelligence/performance-analytics/t_CreateABreakdownRelation.html",
        "columns": _columns(
            user="User who is a member of the group.",
            group="Group that the user is a member of.",
        ),
    },
    "ci_relationships": {
        "description": "A parent and child link between two configuration items, such as an application that runs on a server (ServiceNow `cmdb_rel_ci` table).",
        "docs_url": "https://www.servicenow.com/docs/r/australia/servicenow-platform/configuration-management-database-cmdb/c_CIRelationships.html",
        "columns": _columns(
            parent="Configuration item on the parent side of the relationship.",
            child="Configuration item on the child side of the relationship.",
            type="Relationship type, such as Depends on::Used by or Runs on::Runs.",
        ),
    },
    "journal_entries": {
        "description": "One journal entry, such as an additional comment or a work note, on a record (ServiceNow `sys_journal_field` table).",
        "docs_url": "https://www.servicenow.com/docs/r/yokohama/api-reference/web-services/retrieving-journal-entries.html",
        "columns": {
            "sys_id": _COMMON_COLUMNS["sys_id"],
            "sys_created_on": "Date and time the journal entry was written.",
            "sys_created_by": "User who wrote the journal entry.",
            "name": "Table of the record that the journal entry belongs to, such as `incident`.",
            "element": "Journal field that holds the entry, such as `comments` or `work_notes`.",
            "element_id": "`sys_id` of the record that the journal entry belongs to.",
            "value": "Text of the journal entry.",
        },
    },
    "companies": {
        "description": "A company, such as a customer, vendor or manufacturer, referenced by users, assets and contracts (ServiceNow `core_company` table).",
        "docs_url": "https://www.servicenow.com/docs/r/australia/platform-administration/user-administration/enhanced-nds-for-duplicate-records.html",
        "columns": _columns(
            name="Name of the company.",
            parent="Parent company.",
            customer="Whether the company is a customer.",
            vendor="Whether the company is a vendor.",
            manufacturer="Whether the company is a manufacturer.",
        ),
    },
    "locations": {
        "description": "A physical location, such as a site, building or floor, referenced by users, assets and configuration items (ServiceNow `cmn_location` table).",
        "docs_url": "https://www.servicenow.com/docs/r/australia/employee-service-management/workplace-core/set-loc-type-in-loc-table.html",
        "columns": _columns(
            name="Name of the location.",
            full_name="Full name of the location, including its parent locations.",
            parent="Parent location.",
            company="Company that the location belongs to.",
            street="Street address of the location.",
            city="City of the location.",
            state="State or province of the location.",
            zip="Postal code of the location.",
            country="Country of the location.",
            latitude="Latitude of the location.",
            longitude="Longitude of the location.",
        ),
    },
    "catalog_items": {
        "description": "An item that users can request from the Service Catalog, referenced by requested items and catalog tasks (ServiceNow `sc_cat_item` table).",
        "docs_url": "https://www.servicenow.com/docs/r/australia/servicenow-platform/service-catalog/request-cat-use-case.html",
        "columns": _columns(
            name="Name of the catalog item.",
            short_description="Brief summary of the catalog item.",
            category="Catalog category that the item is shown in.",
            active="Whether users can request the catalog item.",
            sys_class_name="Catalog item class, such as `sc_cat_item_producer` for a record producer.",
        ),
    },
    "approvals": {
        "description": "One approval request for one approver, such as for a change request or a Service Catalog request (ServiceNow `sysapproval_approver` table).",
        "docs_url": "https://www.servicenow.com/docs/r/australia/servicenow-platform/approvals/r_Approvals.html",
        "columns": _columns(
            approver="User who is responsible for approving the related record.",
            state="Stored approval state value, such as `requested`, `approved`, `rejected`, `cancelled` or `not_required`.",
            sysapproval="Task record that the approval is for.",
            document_id="Record that is being approved, on any table.",
            comments="Comments about the approval.",
        ),
    },
    "user_roles": {
        "description": "One role grant to a user, the join between users and roles (ServiceNow `sys_user_has_role` table).",
        "docs_url": "https://www.servicenow.com/docs/r/australia/platform-security/access-control/Role-Mgmt-V2.html",
        "columns": _columns(
            user="User who has the role.",
            role="Role that the user has.",
            inh_count="Number of times the user inherits the role from another role or group.",
        ),
    },
}
