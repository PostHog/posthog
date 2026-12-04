from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType

ENDPOINTS = (
    "CouponCodes",
    "Coupons",
    "CreditNotes",
    "CreditUnits",
    "Customers",
    "Disputes",
    "Einvoices",
    "Events",
    "Features",
    "Invoices",
    "ItemFamilies",
    "ItemPrices",
    "Items",
    "Meters",
    "Orders",
    "PaymentSchedules",
    "PaymentSources",
    "PromotionalCredits",
    "Quotes",
    "Subscriptions",
    "Transactions",
    "UnbilledCharges",
    "Usages",
)

INCREMENTAL_ENDPOINTS = (
    "CreditNotes",
    "Customers",
    "Einvoices",
    "Events",
    "Invoices",
    "ItemFamilies",
    "ItemPrices",
    "Items",
    "Orders",
    "PaymentSchedules",
    "PaymentSources",
    "PromotionalCredits",
    "Quotes",
    "Subscriptions",
    "Transactions",
    "Usages",
)

# Usages are read through `/subscriptions/{id}/usages`, so their `id` is only documented as unique
# per subscription. Coupon codes have no `id`; the code itself is unique and redeemable only once.
PRIMARY_KEYS: dict[str, list[str]] = {
    "CouponCodes": ["code"],
    "Usages": ["subscription_id", "id"],
}

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    "CreditNotes": [
        {
            "label": "updated_at",
            "type": IncrementalFieldType.DateTime,
            "field": "updated_at",
            "field_type": IncrementalFieldType.Integer,
        },
    ],
    "Customers": [
        {
            "label": "updated_at",
            "type": IncrementalFieldType.DateTime,
            "field": "updated_at",
            "field_type": IncrementalFieldType.Integer,
        },
    ],
    "Einvoices": [
        {
            "label": "updated_at",
            "type": IncrementalFieldType.DateTime,
            "field": "updated_at",
            "field_type": IncrementalFieldType.Integer,
        },
    ],
    "Events": [
        {
            "label": "occurred_at",
            "type": IncrementalFieldType.DateTime,
            "field": "occurred_at",
            "field_type": IncrementalFieldType.Integer,
        },
    ],
    "Invoices": [
        {
            "label": "updated_at",
            "type": IncrementalFieldType.DateTime,
            "field": "updated_at",
            "field_type": IncrementalFieldType.Integer,
        },
    ],
    "ItemFamilies": [
        {
            "label": "updated_at",
            "type": IncrementalFieldType.DateTime,
            "field": "updated_at",
            "field_type": IncrementalFieldType.Integer,
        },
    ],
    "ItemPrices": [
        {
            "label": "updated_at",
            "type": IncrementalFieldType.DateTime,
            "field": "updated_at",
            "field_type": IncrementalFieldType.Integer,
        },
    ],
    "Items": [
        {
            "label": "updated_at",
            "type": IncrementalFieldType.DateTime,
            "field": "updated_at",
            "field_type": IncrementalFieldType.Integer,
        },
    ],
    "Orders": [
        {
            "label": "updated_at",
            "type": IncrementalFieldType.DateTime,
            "field": "updated_at",
            "field_type": IncrementalFieldType.Integer,
        },
    ],
    "PaymentSchedules": [
        {
            "label": "updated_at",
            "type": IncrementalFieldType.DateTime,
            "field": "updated_at",
            "field_type": IncrementalFieldType.Integer,
        },
    ],
    "PaymentSources": [
        {
            "label": "updated_at",
            "type": IncrementalFieldType.DateTime,
            "field": "updated_at",
            "field_type": IncrementalFieldType.Integer,
        },
    ],
    "PromotionalCredits": [
        {
            "label": "created_at",
            "type": IncrementalFieldType.DateTime,
            "field": "created_at",
            "field_type": IncrementalFieldType.Integer,
        },
    ],
    "Quotes": [
        {
            "label": "updated_at",
            "type": IncrementalFieldType.DateTime,
            "field": "updated_at",
            "field_type": IncrementalFieldType.Integer,
        },
    ],
    "Subscriptions": [
        {
            "label": "updated_at",
            "type": IncrementalFieldType.DateTime,
            "field": "updated_at",
            "field_type": IncrementalFieldType.Integer,
        },
    ],
    "Transactions": [
        {
            "label": "updated_at",
            "type": IncrementalFieldType.DateTime,
            "field": "updated_at",
            "field_type": IncrementalFieldType.Integer,
        },
    ],
    "Usages": [
        {
            "label": "updated_at",
            "type": IncrementalFieldType.DateTime,
            "field": "updated_at",
            "field_type": IncrementalFieldType.Integer,
        },
    ],
}
