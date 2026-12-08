from dataclasses import dataclass

from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType

# The Resource API lives under /api/v1. Deputy also serves some endpoints under /api/v2, but v2 has no
# list call with a modified-since filter for timesheets, rosters or most other tables.
API_VERSION = "v1"

# Deputy returns at most 500 records per QUERY call.
PAGE_SIZE = 500

PRIMARY_KEY = "Id"
MODIFIED_FIELD = "Modified"
CREATED_FIELD = "Created"


@dataclass(frozen=True)
class DeputyEndpointConfig:
    # The Resource API object name, as in /api/v1/resource/{resource}/QUERY.
    resource: str


# Every Resource API object carries `Created` and `Modified`, and QUERY can filter and sort on
# `Modified`, so every table supports incremental sync.
DEPUTY_ENDPOINTS: dict[str, DeputyEndpointConfig] = {
    "comments": DeputyEndpointConfig(resource="Comment"),
    "companies": DeputyEndpointConfig(resource="Company"),
    "contacts": DeputyEndpointConfig(resource="Contact"),
    "employee_agreements": DeputyEndpointConfig(resource="EmployeeAgreement"),
    "employee_availability": DeputyEndpointConfig(resource="EmployeeAvailability"),
    "employee_roles": DeputyEndpointConfig(resource="EmployeeRole"),
    "employees": DeputyEndpointConfig(resource="Employee"),
    "employment_contracts": DeputyEndpointConfig(resource="EmploymentContract"),
    "events": DeputyEndpointConfig(resource="Event"),
    "journals": DeputyEndpointConfig(resource="Journal"),
    "leave": DeputyEndpointConfig(resource="Leave"),
    "leave_accruals": DeputyEndpointConfig(resource="LeaveAccrual"),
    "memos": DeputyEndpointConfig(resource="Memo"),
    "operational_units": DeputyEndpointConfig(resource="OperationalUnit"),
    "pay_rules": DeputyEndpointConfig(resource="PayRules"),
    "roster_open": DeputyEndpointConfig(resource="RosterOpen"),
    "rosters": DeputyEndpointConfig(resource="Roster"),
    "sales_data": DeputyEndpointConfig(resource="SalesData"),
    "tasks": DeputyEndpointConfig(resource="Task"),
    "teams": DeputyEndpointConfig(resource="Team"),
    "timesheet_pay_returns": DeputyEndpointConfig(resource="TimesheetPayReturn"),
    "timesheets": DeputyEndpointConfig(resource="Timesheet"),
    "training_modules": DeputyEndpointConfig(resource="TrainingModule"),
    "training_records": DeputyEndpointConfig(resource="TrainingRecord"),
}

ENDPOINTS = tuple(DEPUTY_ENDPOINTS)

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: [
        {
            "label": MODIFIED_FIELD,
            "type": IncrementalFieldType.DateTime,
            "field": MODIFIED_FIELD,
            "field_type": IncrementalFieldType.DateTime,
        }
    ]
    for name in ENDPOINTS
}
