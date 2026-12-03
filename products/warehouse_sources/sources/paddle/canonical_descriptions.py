"""Canonical, documentation-sourced descriptions for Paddle endpoints and columns.

Sourced from the official Paddle Billing API reference (https://developer.paddle.com/api-reference).
Keyed by the resource names in `constants.py` (used by `settings.py` `ENDPOINTS`), which match the
`ExternalDataSchema.name` of a synced Paddle table. Columns absent here fall back to LLM enrichment.
"""

from products.warehouse_sources.sources.paddle.constants import (
    ADJUSTMENT_RESOURCE_NAME,
    CUSTOMER_ADDRESS_RESOURCE_NAME,
    CUSTOMER_BUSINESS_RESOURCE_NAME,
    CUSTOMER_CREDIT_BALANCE_RESOURCE_NAME,
    CUSTOMER_PAYMENT_METHOD_RESOURCE_NAME,
    CUSTOMER_RESOURCE_NAME,
    DISCOUNT_GROUP_RESOURCE_NAME,
    DISCOUNT_RESOURCE_NAME,
    EVENT_RESOURCE_NAME,
    EXPLORE_METRICS_RESOURCE_NAME,
    PRICE_RESOURCE_NAME,
    PRODUCT_RESOURCE_NAME,
    SUBSCRIPTION_HISTORY_RESOURCE_NAME,
    SUBSCRIPTION_RESOURCE_NAME,
    TRANSACTION_RESOURCE_NAME,
)
from products.warehouse_sources.sources.sdk import CanonicalDescriptions

# Fields shared by most Paddle Billing entities; merged into each entry so we don't repeat them.
_COMMON_COLUMNS = {
    "id": "Unique Paddle identifier for the object (prefixed by type, e.g. txn_, sub_).",
    "status": "Current status of the object.",
    "created_at": "Time at which the object was created (RFC 3339).",
    "updated_at": "Time at which the object was last updated (RFC 3339).",
    "custom_data": "Set of custom key-value data attached to the object.",
}


def _columns(**overrides: str) -> dict[str, str]:
    return {**_COMMON_COLUMNS, **overrides}


CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    CUSTOMER_RESOURCE_NAME: {
        "description": "A customer who can hold subscriptions and be billed in Paddle.",
        "docs_url": "https://developer.paddle.com/api-reference/customers/overview",
        "columns": _columns(
            email="Customer's email address.",
            name="Customer's full name.",
            locale="Customer's preferred locale (IETF BCP 47 language tag).",
            marketing_consent="Whether the customer has opted in to marketing communications.",
        ),
    },
    DISCOUNT_RESOURCE_NAME: {
        "description": "A discount (coupon) that reduces the amount charged on transactions or subscriptions.",
        "docs_url": "https://developer.paddle.com/api-reference/discounts/overview",
        "columns": _columns(
            description="Internal description of the discount.",
            type="Type of discount: flat, flat_per_seat, or percentage.",
            amount="Amount of the discount (a percentage or a monetary amount, depending on type).",
            currency_code="Three-letter ISO currency code for flat discounts.",
            code="Code customers can enter at checkout to apply the discount, if any.",
            enabled_for_checkout="Whether the discount can be applied at checkout.",
            recur="Whether the discount applies to recurring billing periods.",
            maximum_recurring_intervals="Number of billing periods the recurring discount applies for.",
            usage_limit="Maximum number of times the discount can be redeemed.",
            times_used="Number of times the discount has been redeemed.",
            expires_at="Time at which the discount expires (RFC 3339), if set.",
        ),
    },
    PRICE_RESOURCE_NAME: {
        "description": "A price for a product, including amount, billing cycle, and trial settings.",
        "docs_url": "https://developer.paddle.com/api-reference/prices/overview",
        "columns": _columns(
            product_id="ID of the product this price belongs to.",
            description="Internal description of the price.",
            name="Name of the price, shown to customers.",
            type="Whether the price is standard or custom.",
            billing_cycle="Billing cycle (interval and frequency) for recurring prices; null for one-time.",
            trial_period="Trial period (interval and frequency) offered before billing starts, if any.",
            tax_mode="How tax is calculated for the price (account_setting, external, or internal).",
            unit_price="Base unit price (amount and currency_code) for the price.",
            quantity="Allowed minimum and maximum quantity for the price.",
        ),
    },
    PRODUCT_RESOURCE_NAME: {
        "description": "A product or service you sell, which prices are attached to.",
        "docs_url": "https://developer.paddle.com/api-reference/products/overview",
        "columns": _columns(
            name="The product's name.",
            description="Description of the product.",
            type="Whether the product is standard or custom.",
            tax_category="Tax category that determines the tax rate applied (e.g. standard, saas, ebook).",
            image_url="URL of the product's image.",
        ),
    },
    SUBSCRIPTION_RESOURCE_NAME: {
        "description": "A customer's recurring billing arrangement against one or more prices.",
        "docs_url": "https://developer.paddle.com/api-reference/subscriptions/overview",
        "columns": _columns(
            customer_id="ID of the customer who owns the subscription.",
            address_id="ID of the customer address used for the subscription.",
            business_id="ID of the customer business associated with the subscription, if any.",
            currency_code="Three-letter ISO currency code the subscription bills in.",
            collection_mode="How the subscription is collected: automatic or manual.",
            started_at="Time at which the subscription started (RFC 3339).",
            first_billed_at="Time at which the subscription was first billed (RFC 3339).",
            next_billed_at="Time at which the subscription will next bill (RFC 3339).",
            paused_at="Time at which the subscription was paused (RFC 3339), if applicable.",
            canceled_at="Time at which the subscription was canceled (RFC 3339), if applicable.",
            current_billing_period="Start and end of the current billing period.",
            billing_cycle="Billing cycle (interval and frequency) of the subscription.",
            items="Line items (prices and quantities) included in the subscription.",
        ),
    },
    TRANSACTION_RESOURCE_NAME: {
        "description": "A financial transaction — a payment, refund, or credit — for a customer.",
        "docs_url": "https://developer.paddle.com/api-reference/transactions/overview",
        "columns": _columns(
            customer_id="ID of the customer the transaction is for.",
            subscription_id="ID of the subscription the transaction relates to, if any.",
            invoice_id="ID of the invoice generated for the transaction, if any.",
            invoice_number="Human-readable invoice number for the transaction, if any.",
            origin="What triggered the transaction (e.g. web, subscription_recurring, api).",
            currency_code="Three-letter ISO currency code of the transaction.",
            collection_mode="How the transaction is collected: automatic or manual.",
            billed_at="Time at which the transaction was billed (RFC 3339); the incremental cursor.",
            details="Calculated totals and tax breakdown for the transaction.",
            items="Line items (prices and quantities) included in the transaction.",
            payments="Payment attempts made against the transaction.",
        ),
    },
    ADJUSTMENT_RESOURCE_NAME: {
        "description": "A refund or credit applied to a transaction, reducing or returning charged amounts.",
        "docs_url": "https://developer.paddle.com/api-reference/adjustments/overview",
        "columns": _columns(
            action="Type of adjustment: refund, credit, chargeback, chargeback_reverse, or chargeback_warning.",
            type="Scope of the adjustment: full for the transaction grand total or partial for specific line items.",
            transaction_id="ID of the transaction the adjustment is against.",
            subscription_id="ID of the subscription related to the adjustment, if any.",
            customer_id="ID of the customer the adjustment is for.",
            reason="Reason given for the adjustment.",
            currency_code="Three-letter ISO currency code of the adjustment.",
            items="Line items the adjustment applies to.",
            totals="Calculated totals (subtotal, tax, total) for the adjustment.",
            payout_totals="Adjustment totals in your payout currency.",
        ),
    },
    EXPLORE_METRICS_RESOURCE_NAME: {
        "description": (
            "Daily (monthly for subscriptions) account totals from Paddle Explore metrics: revenue, transactions, "
            "refunds, chargebacks, checkout conversion, MRR, and MRR growth. One row per entity, measure, and time bucket."
        ),
        "docs_url": "https://developer.paddle.com/api-reference/metrics/run-explore-metrics-query",
        "columns": {
            "entity": "Explore entity the measure comes from (e.g. transactions.completed, adjustments.refunds, checkouts, subscriptions).",
            "interval": "Time bucket size: day, or month for entities that only support monthly buckets.",
            "timestamp": "Start of the time bucket in UTC (RFC 3339); the incremental cursor.",
            "measure": "Measure name: {agg}_{field} (e.g. sum_gross_revenue, count_id), or the field name for derived measures (e.g. mrr, checkout_conversion).",
            "field": "Source field the measure is computed from. Empty for derived measures.",
            "agg": "Aggregation applied to the field: sum, count, or count_distinct. Empty for derived measures.",
            "value_type": "Value type of the measure: currency, integer, decimal, or string.",
            "value": "Measure value as a string. Currency values are in the smallest currency unit (e.g. cents).",
            "currency_code": "Three-letter ISO currency code for currency values, derived from your balance currency.",
            "updated_at": "Time at which Paddle last refreshed the data behind this metric (RFC 3339).",
        },
    },
    DISCOUNT_GROUP_RESOURCE_NAME: {
        "description": "Discount groups, used to organize discounts into categories. Not shown to customers.",
        "docs_url": "https://developer.paddle.com/api-reference/discount-groups/list-discount-groups",
        "columns": _columns(
            id="Unique Paddle ID for the discount group, prefixed with dsg_.",
            status="Whether the discount group is active or archived.",
            name="Unique name of the discount group, used for categorization. Not shown to customers.",
            import_meta="Import information for the discount group. Null if it was not imported.",
        ),
    },
    CUSTOMER_ADDRESS_RESOURCE_NAME: {
        "description": (
            "Addresses saved for each customer, active and archived. "
            "Join on address_id from subscriptions and transactions."
        ),
        "docs_url": "https://developer.paddle.com/api-reference/addresses/list-addresses",
        "columns": _columns(
            id="Unique Paddle ID for the address, prefixed with add_.",
            status="Whether the address is active or archived.",
            customer_id="Paddle ID of the customer the address belongs to, prefixed with ctm_.",
            description="Memorable description for the address.",
            first_line="First line of the address.",
            second_line="Second line of the address.",
            city="City of the address.",
            postal_code="ZIP or postal code of the address.",
            region="State, county, or region of the address.",
            country_code="Two-letter ISO 3166-1 alpha-2 country code of the address.",
            import_meta="Import information for the address. Null if it was not imported.",
        ),
    },
    CUSTOMER_BUSINESS_RESOURCE_NAME: {
        "description": (
            "Businesses saved for each customer, active and archived. "
            "Join on business_id from subscriptions and transactions."
        ),
        "docs_url": "https://developer.paddle.com/api-reference/businesses/list-businesses",
        "columns": _columns(
            id="Unique Paddle ID for the business, prefixed with biz_.",
            status="Whether the business is active or archived.",
            customer_id="Paddle ID of the customer the business belongs to, prefixed with ctm_.",
            name="Name of the business.",
            company_number="Company number of the business.",
            tax_identifier="Tax or VAT number of the business.",
            contacts="Contacts for the business (name and email), typically used to send invoices.",
            import_meta="Import information for the business. Null if it was not imported.",
        ),
    },
    SUBSCRIPTION_HISTORY_RESOURCE_NAME: {
        "description": (
            "History entries for each subscription: one row per change, such as creation, activation, pause, "
            "cancellation, or plan change. Paddle began recording history on June 29, 2026."
        ),
        "docs_url": "https://developer.paddle.com/api-reference/subscription-history/list-subscription-history",
        "columns": {
            "id": "Unique Paddle ID for the history entry, prefixed with subhis_.",
            "group_id": "Paddle ID of the history group, prefixed with subhisgrp_. Entries from the same request share it.",
            "subscription_id": "Paddle ID of the subscription the entry relates to, prefixed with sub_.",
            "occurred_at": "Time at which the change happened (RFC 3339); the incremental cursor.",
            "source": "Where the change originated, such as checkout, customer_portal, api, or system.",
            "actor": "The actor that made the change: its type and Paddle ID.",
            "reason": "Why the change was made. Only set for some actions.",
            "detail": "Details of the change. The action field names the change, and the other fields depend on it.",
        },
    },
    EVENT_RESOURCE_NAME: {
        "description": (
            "Event stream of the account: one row per change to a Paddle entity, such as a created customer or "
            "a completed transaction. Paddle keeps events for 90 days, so the first sync reads only the last 90 days."
        ),
        "docs_url": "https://developer.paddle.com/api-reference/events/list-events",
        "columns": {
            "event_id": "Unique Paddle ID for the event, prefixed with evt_.",
            "event_type": "Type of event, such as transaction.completed or subscription.updated.",
            "occurred_at": "Time at which the event occurred (RFC 3339); the incremental cursor.",
            "data": "The new or changed entity, in the shape of that entity.",
        },
    },
    CUSTOMER_PAYMENT_METHOD_RESOURCE_NAME: {
        "description": "Payment methods that each customer saved, active and archived customers included.",
        "docs_url": "https://developer.paddle.com/api-reference/payment-methods/list-payment-methods",
        "columns": {
            "id": "Unique Paddle ID for the payment method, prefixed with paymtd_.",
            "customer_id": "Paddle ID of the customer the payment method is saved for, prefixed with ctm_.",
            "address_id": "Paddle ID of the address for the payment method, prefixed with add_.",
            "type": "Type of payment method saved, such as card or paypal.",
            "card": "Card details (card type, last four digits, expiry). Null unless type is card.",
            "paypal": "PayPal details. Null unless type is paypal.",
            "origin": "How the payment method was saved, such as saved_during_purchase.",
            "saved_at": "Time at which the payment method was saved (RFC 3339).",
            "updated_at": "Time at which the payment method was last updated (RFC 3339).",
        },
    },
    CUSTOMER_CREDIT_BALANCE_RESOURCE_NAME: {
        "description": "Current account credit of each customer, one row per customer and currency.",
        "docs_url": "https://developer.paddle.com/api-reference/customers/list-credit-balances",
        "columns": {
            "customer_id": "Paddle ID of the customer the credit balance is for, prefixed with ctm_.",
            "currency_code": "Three-letter ISO 4217 currency code of the credit balance.",
            "balance": "Totals of the credit balance: available, reserved for billed transactions, and used.",
        },
    },
}
