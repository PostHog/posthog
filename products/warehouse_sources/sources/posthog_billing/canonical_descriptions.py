from products.warehouse_sources.sources.sdk import CanonicalDescriptions

_DOCS_URL = "https://posthog.com/docs/api"

CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "spend_daily": {
        "description": "What the PostHog organization spent each day, per billed usage type and project, in US dollars. Covers this project only, unless the source includes every project. A first sync leaves out days with no spend. Later syncs write zero for the recent days they read again.",
        "docs_url": _DOCS_URL,
        "columns": {
            "date": "Usage day (UTC) that the spend is for.",
            "usage_type": "Billed resource the spend is for, such as event_count_in_period or recording_count_in_period. This is a usage type, not a product key, so it does not match the key column of the forecast table.",
            "project_id": "ID of the PostHog project that the spend comes from. Join to the projects table for its name.",
            "product": "Readable name of the usage type.",
            "amount_usd": "Spend for the day, usage type and project, in US dollars.",
        },
    },
    "usage_daily": {
        "description": "How much of each billed PostHog resource the organization used each day, per project. Covers this project only, unless the source includes every project. A first sync leaves out days with no usage. Later syncs write zero for the recent days they read again.",
        "docs_url": _DOCS_URL,
        "columns": {
            "date": "Usage day (UTC).",
            "usage_type": "Billed resource, such as event_count_in_period or recording_count_in_period. Units differ by type, so values only add up within one type.",
            "project_id": "ID of the PostHog project that the usage comes from. Join to the projects table for its name.",
            "product": "Readable name of the usage type.",
            "usage": "Units of the resource used that day in that project.",
        },
    },
    "invoices": {
        "description": "The organization's PostHog invoices, one row per invoice.",
        "docs_url": _DOCS_URL,
        "columns": {
            "id": "ID of the invoice.",
            "number": "Invoice number shown on the document.",
            "status": "State of the invoice: open, paid, uncollectible or void.",
            "currency": "Currency of the invoice amounts.",
            "subtotal": "Total before discounts and tax, as a decimal string.",
            "total": "Total after discounts and tax, as a decimal string.",
            "amount_due": "Amount still to pay, as a decimal string.",
            "amount_paid": "Amount paid, as a decimal string.",
            "period_start": "Start of the billing period the invoice covers.",
            "period_end": "End of the billing period the invoice covers.",
            "created": "When the invoice was created.",
            "due_date": "When payment is due, if the invoice has a due date.",
        },
    },
    "forecast": {
        "description": "The projected usage and spend of each product and add-on by the end of the current billing period. Each sync replaces the table.",
        "docs_url": _DOCS_URL,
        "columns": {
            "kind": "Whether the row is a product or an add-on.",
            "key": "Key of the product or add-on.",
            "parent_key": "Key of the product an add-on belongs to. Empty for products.",
            "usage_key": "Usage type the product is billed on.",
            "projected_usage": "Usage projected by the end of the billing period.",
            "projected_amount_usd": "Spend projected by the end of the billing period, in US dollars, as a decimal string.",
            "projected_amount_usd_with_limit": "Projected spend capped at the product's billing limit, in US dollars.",
            "tier_forecast": "Projected usage and spend in each pricing tier.",
            "billing_period_start": "Start of the current billing period.",
            "billing_period_end": "End of the current billing period.",
            "computed_at": "When billing computed the forecast.",
            "total_projected_amount_usd": "Projected spend of the whole organization for the period, in US dollars. The same on every row.",
            "total_projected_amount_usd_with_limit": "Projected spend of the whole organization, capped at billing limits. The same on every row.",
            "total_projected_amount_usd_after_discount": "Projected spend of the whole organization after discounts. The same on every row.",
            "total_projected_amount_usd_with_limit_after_discount": "Projected spend of the whole organization, capped at billing limits, after discounts. The same on every row.",
        },
    },
    "projects": {
        "description": "This project, or every project the organization has reported usage for, including deleted ones, when the source includes every project.",
        "docs_url": _DOCS_URL,
        "columns": {
            "id": "ID of the project, as in the project_id column of the usage and spend tables.",
            "name": "Name of the project. Empty when the project is deleted.",
            "deleted": "Whether the project has been deleted.",
        },
    },
}
