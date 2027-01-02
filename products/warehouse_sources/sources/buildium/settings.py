from products.warehouse_sources.sources.sdk import incremental_field

BASE_URL = "https://api.buildium.com"
PAGE_SIZE = 1000
ENDPOINTS = {
    "rental_properties": "rentals",
    "rental_units": "rentals/units",
    "leases": "leases",
    "tenants": "leases/tenants",
    "rental_owners": "rentals/owners",
    "vendors": "vendors",
    "bills": "bills",
    "general_ledger_accounts": "glaccounts",
    "work_orders": "workorders",
    "applicants": "applicants",
    "bank_accounts": "bankaccounts",
    "general_ledger_transactions": "generalledger/transactions",
    "lease_transactions": "leases/{leaseId}/transactions",
    "lease_outstanding_balances": "leases/outstandingbalances",
    "inventory_assets": "inventoryassets",
    "inventory_storages": "inventorystorages",
    "asset_categories": "assetcategories",
    "custom_field_definitions": "customfields/entityType/{entityType}/definitions",
    "rent_schedules": "leases/rent",
    "bill_payments": "bills/{billId}/payments",
    "tasks": "tasks",
    "task_history": "tasks/{taskId}/history",
}
# Other list responses omit update timestamps, even when their endpoints accept update filters.
# Rent schedules carry one, but their update filter refuses a range over 365 days, so they stay full refresh.
INCREMENTAL_FIELDS = {
    name: [incremental_field("LastUpdatedDateTime")]
    for name in ("leases", "applicants", "general_ledger_transactions", "tasks")
}
# The tasks update filter takes a date, not a date and time.
DATE_ONLY_UPDATE_FILTERS = ("tasks",)
# Child endpoint -> (parent endpoint, path parameter filled with the parent's Id).
FAN_OUT_PARENTS = {
    "lease_transactions": ("leases", "leaseId"),
    "bill_payments": ("bills", "billId"),
    "task_history": ("tasks", "taskId"),
}
PRIMARY_KEYS = {
    "lease_transactions": ["_leases_Id", "Id"],
    "lease_outstanding_balances": ["LeaseId"],
    # One payment can settle several bills, so it is listed under each of them.
    "bill_payments": ["_bills_Id", "Id"],
    "task_history": ["_tasks_Id", "Id"],
}
ORDER_BY = {"lease_outstanding_balances": "LeaseId asc"}
# The full account number is not needed for analysis, and the masked AccountNumber column stays.
EXCLUDED_COLUMNS = {"bank_accounts": ("AccountNumberUnmasked",)}
# Endpoints that need a parent id or required filters are probed through the list they depend on.
CREDENTIAL_PROBE_PATHS = {
    "lease_transactions": "leases",
    "bill_payments": "bills",
    "task_history": "tasks",
    "general_ledger_transactions": "glaccounts",
    "custom_field_definitions": "customfields/entityType/Rentals/definitions",
}
# These lists return every row in one response and accept no paging or sort options.
UNPAGINATED_ENDPOINTS = ("inventory_storages", "asset_categories", "custom_field_definitions")
# Custom field definitions are listed per entity type, so the table reads each type in turn.
CUSTOM_FIELD_ENTITY_TYPES = (
    "Rentals",
    "Associations",
    "RentalUnits",
    "AssociationUnits",
    "RentalTenants",
    "AssociationTenants",
    "AssociationOwners",
    "Vendors",
    "Leases",
    "RentalOwners",
    "Tasks",
    "WorkOrders",
    "Projects",
    "OwnershipAccounts",
    "Prospects",
    "Applicants",
    "UnitListings",
)

GL_ACCOUNTS_PATH = "glaccounts"
# Buildium rejects query strings over 4096 characters, and each repeated glaccountids value takes
# up to 24 characters, so larger charts of accounts are requested in batches.
GL_ACCOUNT_BATCH_SIZE = 150
# The transactions endpoint requires a date range. These bounds cover every transaction date.
GL_TRANSACTIONS_START_DATE = "1900-01-01"
GL_TRANSACTIONS_END_DATE = "2099-12-31"

AUTH_ERROR = "Buildium authentication failed. Check your API client ID and secret."
PERMISSION_ERROR = "Buildium denied access. Enable Open API and grant your API key View access to the selected data."
