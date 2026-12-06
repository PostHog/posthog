/**
 * Auto-generated from the Django backend OpenAPI schema.
 * To modify these types, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
export type BillingOverviewResponseApiProductsItem = { [key: string]: unknown }

export interface BillingManagedByPartnerApi {
    /** Name of the partner that pays for this organization. Can be empty. */
    partner_name: string
}

export interface BillingOverviewResponseApi {
    /** @nullable */
    customer_id?: string | null
    /** @nullable */
    billing_plan?: string | null
    /** @nullable */
    subscription_level?: string | null
    has_active_subscription?: boolean
    is_annual_plan_customer?: boolean
    /** @nullable */
    free_trial_until?: string | null
    /** @nullable */
    current_total_amount_usd?: string | null
    /** @nullable */
    current_total_amount_usd_after_discount?: string | null
    /** @nullable */
    projected_total_amount_usd?: string | null
    /** @nullable */
    projected_total_amount_usd_after_discount?: string | null
    /** @nullable */
    projected_total_amount_usd_with_limit?: string | null
    /** @nullable */
    projected_total_amount_usd_with_limit_after_discount?: string | null
    /** @nullable */
    discount_amount_usd?: string | null
    /** @nullable */
    discount_percent?: number | null
    /** @nullable */
    amount_off_expires_at?: string | null
    /** @nullable */
    startup_program_label?: string | null
    /** @nullable */
    startup_program_label_previous?: string | null
    stripe_portal_url?: string | null
    external_billing_provider_invoices_url?: string | null
    /** Subscribed and available products/addons with pricing, plan, limit, usage, and entitlement metadata. */
    products?: BillingOverviewResponseApiProductsItem[]
    available_product_features?: string[]
    usage_summary?: unknown
    billing_period?: unknown
    custom_limits_usd?: unknown
    next_period_custom_limits_usd?: unknown
    trial?: unknown
    license?: unknown
    account_owner?: unknown
    customer_trust_scores?: unknown
    never_drop_data?: boolean
    /** Set when a provisioning partner pays for this organization and the organization has no Stripe customer of its own. Self-serve subscription and payment changes are refused while it is set. Null otherwise. */
    billing_managed_by_partner: BillingManagedByPartnerApi | null
}

/**
 * Spend limit in USD for each product or usage key. Null removes the limit for that key.
 */
export type PatchedBillingLimitsUpdateRequestApiCustomLimitsUsd = { [key: string]: number | null }

export interface PatchedBillingLimitsUpdateRequestApi {
    /** Spend limit in USD for each product or usage key. Null removes the limit for that key. */
    custom_limits_usd?: PatchedBillingLimitsUpdateRequestApiCustomLimitsUsd
    /** Product type whose limit for the next billing period is removed. */
    reset_limit_next_period?: string
}

export interface BillingActivationRequestApi {
    /** Organization selected when this payment flow started. */
    organization_id: string
    /** Product and plan keys to activate. */
    products?: string
    /** Product that prompted the subscription upgrade. */
    intent_product?: string
    /** JSON-encoded custom product limits to apply on activation. */
    custom_limits_usd?: string
}

export interface BillingActivationResponseApi {
    /** Whether the subscription was activated. */
    success?: boolean
    /** Whether payment details are required. */
    must_setup_payment?: boolean
    /** Products activated by this request. */
    products?: string[]
    /**
     * Reason activation failed.
     * @nullable
     */
    error?: string | null
}

export interface BillingPaymentOrganizationApi {
    /** Organization selected when this payment flow started. */
    organization_id: string
}

export interface BillingAuthorizationResponseApi {
    /** Stripe client secret for the authorization intent. */
    clientSecret?: string
    /** Whether authorization completed without a payment form. */
    success?: boolean
}

export interface BillingAuthorizationStatusRequestApi {
    /** Organization selected when this payment flow started. */
    organization_id: string
    /**
     * Stripe payment intent created for this organization.
     * @nullable
     */
    payment_intent_id?: string | null
}

export interface BillingAuthorizationStatusResponseApi {
    /** Authorization status: loading, success, or failed. */
    status?: string
    /**
     * Reason authorization failed.
     * @nullable
     */
    error?: string | null
    /** Whether authorization completed without a payment form. */
    success?: boolean
}

export interface ClaimCouponApi {
    /** Coupon code to redeem. Give this or `campaign_slug`, never both. Needs billing access. */
    code?: string
    /** Slug of a campaign to redeem. Give this or `code`, never both. Any organization member can redeem an allowlisted campaign. */
    campaign_slug?: string
}

export interface BillingCouponClaimResponseApi {
    /**
     * Name of the campaign the claimed coupon belongs to.
     * @nullable
     */
    campaign?: string | null
    /**
     * When the claimed coupon credit expires, if it does.
     * @nullable
     */
    expires_at?: string | null
}

export interface BillingClaimedCouponApi {
    /** Coupon code that was claimed. */
    code: string
    /** Name of the campaign the coupon belongs to. */
    campaign_name: string
    /**
     * Slug of the campaign, if it has one.
     * @nullable
     */
    campaign_slug: string | null
    /** When the coupon was claimed. */
    claimed_at: string
    /**
     * When the coupon credit expires, if it does.
     * @nullable
     */
    expires_at: string | null
    /** Coupon state: `claimed` or `expired`. */
    status: string
}

export interface BillingCouponsOverviewResponseApi {
    /** Coupons the organization has claimed, active and expired. */
    claimed_coupons: BillingClaimedCouponApi[]
}

export interface BillingCreditBracketApi {
    /** Smallest annual credit amount in USD that gets this discount. */
    annual_credit_from_inclusive: number
    /**
     * Annual credit amount in USD where the next bracket starts. Null for the last bracket.
     * @nullable
     */
    annual_credit_to_exclusive?: number | null
    /** Discount for this bracket, as a fraction from 0 to 1. */
    discount: number
}

export interface BillingCreditsOverviewResponseApi {
    /** Whether the organization can buy prepaid credits at a discount. */
    eligible?: boolean
    /** State of the latest credit purchase: `none`, `pending`, or `paid`. */
    status?: string
    /**
     * Monthly spend in USD that billing suggests as the base of a credit purchase.
     * @nullable
     */
    estimated_monthly_credit_amount_usd?: number | null
    /**
     * Hosted invoice for a pending credit purchase.
     * @nullable
     */
    invoice_url?: string | null
    /**
     * How the pending credit purchase is paid: `charge_automatically` or `send_invoice`.
     * @nullable
     */
    collection_method?: string | null
    /**
     * Last four digits of the card on file.
     * @nullable
     */
    cc_last_four?: string | null
    /**
     * Billing email that gets invoices.
     * @nullable
     */
    email?: string | null
    /** Discount for each range of annual credit amounts. */
    credit_brackets?: BillingCreditBracketApi[]
}

export interface BillingCreditsPurchaseRequestApi {
    /** Amount of credits in USD to buy for one year. */
    annual_credit_amount_usd: number
    /** How to pay: `charge_automatically` charges the card on file, `send_invoice` emails an invoice. */
    collection_method: string
}

export interface BillingDeactivateRequestApi {
    /** Comma-separated product types to unsubscribe from. */
    products: string
}

export interface BillingInvoiceSummaryResponseApi {
    /**
     * Link to pay the invoices: the hosted invoice when there is one, the billing portal otherwise.
     * @nullable
     */
    link?: string | null
    /**
     * Number of invoices with the requested status.
     * @nullable
     */
    count?: number | null
}

export interface PatchedLicenseKeyApi {
    /** License key to activate on this self-hosted instance. */
    license?: string
}

export interface BillingPeriodResponseApi {
    /**
     * Start of the organization's current billing period, or null when billing has not synced a period.
     * @nullable
     */
    current_period_start: string | null
    /**
     * End of the organization's current billing period, or null when billing has not synced a period.
     * @nullable
     */
    current_period_end: string | null
}

/**
 * * `type` - type
 * * `team` - team
 * * `multiple` - multiple
 */
export type BreakdownTypeEnumApi = (typeof BreakdownTypeEnumApi)[keyof typeof BreakdownTypeEnumApi]

export const BreakdownTypeEnumApi = {
    Type: 'type',
    Team: 'team',
    Multiple: 'multiple',
} as const

export interface BillingTimeSeriesPointApi {
    id?: number
    label?: string
    data?: number[]
    dates?: string[]
    breakdown_type?: BreakdownTypeEnumApi | null
    breakdown_value?: unknown
}

export interface BillingSpendTimeSeriesResponseApi {
    status?: string
    type?: string
    customer_id?: number
    results: BillingTimeSeriesPointApi[]
    team_id_options?: number[]
    next?: string
    total_count?: number
    /** Usage dates (YYYY-MM-DD) in the requested range where the organization's known reported billing-period assignment changes. These dates can differ from subscription renewal dates. Organization-wide, even on filtered or project-scoped responses, and independent of interval and pagination. An empty or omitted list does not establish whether a renewal occurred. */
    pricing_reset_dates?: string[]
}

export interface BillingStartupApplicationRequestApi {
    /** Organization that applies to the startup program. */
    organization_id: string
    /** Program to apply to: `YC` or `startup`. */
    program: string
    /**
     * Number of YC merch items the founders want.
     * @nullable
     */
    yc_merch_count?: number | null
    /**
     * YC Bookface link that proves the founder is in YC.
     * @nullable
     */
    yc_verification_url?: string | null
    /**
     * YC batch, for example `W25`.
     * @nullable
     */
    yc_batch?: string | null
    /**
     * Uploaded screenshot that proves the founder is in YC.
     * @nullable
     */
    yc_proof_screenshot_url?: string | null
    /**
     * Total funding raised, in USD.
     * @nullable
     */
    raised?: string | null
    /**
     * Date the company was incorporated, as YYYY-MM-DD.
     * @nullable
     */
    incorporation_date?: string | null
    /**
     * Partner that referred the startup, in lowercase.
     * @nullable
     */
    referrer?: string | null
}

export interface BillingSwitchPlanRequestApi {
    /** Product the organization is subscribed to now. */
    from_product_key: string
    /** Plan the organization is subscribed to now. */
    from_plan_key: string
    /** Product to switch to. */
    to_product_key: string
    /** Plan to switch to. */
    to_plan_key: string
}

export interface BillingTrialActivationRequestApi {
    /** Trial type: `autosubscribe` or `standard`. */
    type: string
    /** Product type or plan the trial is for. */
    target: string
}

export interface BillingTimeSeriesResponseApi {
    status?: string
    type?: string
    customer_id?: number
    results: BillingTimeSeriesPointApi[]
    team_id_options?: number[]
    next?: string
    total_count?: number
}

export interface BillingTeamOptionsResponseApi {
    /** Project ids that appear in the organization's usage reports. */
    team_id_options: number[]
}

/**
 * * `spend` - Spend
 * * `projected_spend` - Projected spend
 */
export type BillingAlertConfigurationMetricEnumApi =
    (typeof BillingAlertConfigurationMetricEnumApi)[keyof typeof BillingAlertConfigurationMetricEnumApi]

export const BillingAlertConfigurationMetricEnumApi = {
    Spend: 'spend',
    ProjectedSpend: 'projected_spend',
} as const

/**
 * * `not_firing` - Not firing
 * * `firing` - Firing
 * * `errored` - Errored
 * * `snoozed` - Snoozed
 * * `broken` - Broken
 */
export type BillingAlertConfigurationStateEnumApi =
    (typeof BillingAlertConfigurationStateEnumApi)[keyof typeof BillingAlertConfigurationStateEnumApi]

export const BillingAlertConfigurationStateEnumApi = {
    NotFiring: 'not_firing',
    Firing: 'firing',
    Errored: 'errored',
    Snoozed: 'snoozed',
    Broken: 'broken',
} as const

/**
 * * `slack` - Slack
 * * `webhook` - Webhook
 * * `teams` - Microsoft Teams
 */
export type BillingAlertDestinationTypeEnumApi =
    (typeof BillingAlertDestinationTypeEnumApi)[keyof typeof BillingAlertDestinationTypeEnumApi]

export const BillingAlertDestinationTypeEnumApi = {
    Slack: 'slack',
    Webhook: 'webhook',
    Teams: 'teams',
} as const

export interface BillingAlertDestinationCreateDataApi {
    /** Destination type.
     *
     * * `slack` - Slack
     * * `webhook` - Webhook
     * * `teams` - Microsoft Teams */
    type: BillingAlertDestinationTypeEnumApi
    /** Slack integration ID in the alert's home project. */
    slack_workspace_id?: number
    /** Slack channel ID for alert delivery. */
    slack_channel_id?: string
    /** Optional Slack channel name shown in the UI. */
    slack_channel_name?: string
    /** HTTPS webhook URL for webhook or Microsoft Teams delivery. */
    webhook_url?: string
}

export interface BillingAlertDestinationChangesApi {
    /**
     * IDs of destinations to remove. An ID of another alert is ignored.
     * @maxItems 100
     */
    delete?: string[]
    /** Destinations to add, at most 5 per alert. */
    create?: BillingAlertDestinationCreateDataApi[]
}

/**
 * A billing alert, read from and written to its platform row.
 */
export interface BillingAlertConfigurationApi {
    /** Unique identifier for this billing alert. */
    readonly id: string
    /** Project that runs this alert's checks. Its Slack integrations are the ones a Slack destination can use. */
    readonly home_team_id: number
    /**
     * Display name for this billing alert.
     * @maxLength 160
     */
    name: string
    /** Whether the hourly check evaluates this alert. */
    enabled?: boolean
    /** Billing-period total to evaluate: spend is the current period's total so far, projected_spend is the projected period-end total with billing limits applied. Both are after discount.
     *
     * * `spend` - Spend
     * * `projected_spend` - Projected spend */
    metric: BillingAlertConfigurationMetricEnumApi
    /**
     * Amount in USD. The alert fires when the billing-period total reaches it.
     * @pattern ^-?\d{0,14}(?:\.\d{0,6})?$
     */
    threshold_value: string
    /** Current lifecycle state of this alert.
     *
     * * `not_firing` - Not firing
     * * `firing` - Firing
     * * `errored` - Errored
     * * `snoozed` - Snoozed
     * * `broken` - Broken */
    readonly state: BillingAlertConfigurationStateEnumApi
    /**
     * When the mute ends, or null when the alert is not muted. Set it with the mute endpoint.
     * @nullable
     */
    readonly snoozed_until: string | null
    /**
     * When the next hourly check is due.
     * @nullable
     */
    readonly next_check_at: string | null
    /**
     * When a notification was last sent for this alert.
     * @nullable
     */
    readonly last_notified_at: string | null
    /** Number of checks in a row that failed to read billing data. */
    readonly consecutive_failures: number
    /** Types of this alert's notification destinations. List them in full with the destinations endpoint. */
    readonly destination_types: readonly BillingAlertDestinationTypeEnumApi[]
    /** Destinations to add or remove in the same transaction as this write. */
    destination_changes?: BillingAlertDestinationChangesApi
    /**
     * User ID that created this alert.
     * @nullable
     */
    readonly created_by_id: number | null
    /** When this alert was created. */
    readonly created_at: string
    /** When this alert was last updated. */
    readonly updated_at: string
}

export interface PaginatedBillingAlertConfigurationListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: BillingAlertConfigurationApi[]
}

/**
 * A billing alert, read from and written to its platform row.
 */
export interface PatchedBillingAlertConfigurationApi {
    /** Unique identifier for this billing alert. */
    readonly id?: string
    /** Project that runs this alert's checks. Its Slack integrations are the ones a Slack destination can use. */
    readonly home_team_id?: number
    /**
     * Display name for this billing alert.
     * @maxLength 160
     */
    name?: string
    /** Whether the hourly check evaluates this alert. */
    enabled?: boolean
    /** Billing-period total to evaluate: spend is the current period's total so far, projected_spend is the projected period-end total with billing limits applied. Both are after discount.
     *
     * * `spend` - Spend
     * * `projected_spend` - Projected spend */
    metric?: BillingAlertConfigurationMetricEnumApi
    /**
     * Amount in USD. The alert fires when the billing-period total reaches it.
     * @pattern ^-?\d{0,14}(?:\.\d{0,6})?$
     */
    threshold_value?: string
    /** Current lifecycle state of this alert.
     *
     * * `not_firing` - Not firing
     * * `firing` - Firing
     * * `errored` - Errored
     * * `snoozed` - Snoozed
     * * `broken` - Broken */
    readonly state?: BillingAlertConfigurationStateEnumApi
    /**
     * When the mute ends, or null when the alert is not muted. Set it with the mute endpoint.
     * @nullable
     */
    readonly snoozed_until?: string | null
    /**
     * When the next hourly check is due.
     * @nullable
     */
    readonly next_check_at?: string | null
    /**
     * When a notification was last sent for this alert.
     * @nullable
     */
    readonly last_notified_at?: string | null
    /** Number of checks in a row that failed to read billing data. */
    readonly consecutive_failures?: number
    /** Types of this alert's notification destinations. List them in full with the destinations endpoint. */
    readonly destination_types?: readonly BillingAlertDestinationTypeEnumApi[]
    /** Destinations to add or remove in the same transaction as this write. */
    destination_changes?: BillingAlertDestinationChangesApi
    /**
     * User ID that created this alert.
     * @nullable
     */
    readonly created_by_id?: number | null
    /** When this alert was created. */
    readonly created_at?: string
    /** When this alert was last updated. */
    readonly updated_at?: string
}

export interface BillingAlertCheckNowResponseApi {
    /**
     * The billing-period total in USD, or null when billing has no total yet.
     * @nullable
     * @pattern ^-?\d{0,14}(?:\.\d{0,6})?$
     */
    current_value: string | null
    /** Whether the billing-period total reaches the alert's threshold. */
    threshold_breached: boolean
}

export interface BillingAlertDestinationApi {
    /** ID of the destination. Send it in destination_changes.delete to remove it. */
    id: string
    /** Destination type.
     *
     * * `slack` - Slack
     * * `webhook` - Webhook
     * * `teams` - Microsoft Teams */
    type: BillingAlertDestinationTypeEnumApi
    /**
     * Slack channel name, when type is slack and a name was saved.
     * @nullable
     */
    slack_channel_name: string | null
    /**
     * Slack channel ID, when type is slack.
     * @nullable
     */
    slack_channel_id: string | null
    /**
     * Webhook endpoint reduced to scheme and host, when type is webhook or teams. The rest can carry a secret.
     * @nullable
     */
    webhook_url: string | null
}

/**
 * * `check` - Check
 * * `enable` - Enable
 * * `disable` - Disable
 * * `snooze` - Snooze
 * * `unsnooze` - Unsnooze
 * * `reset` - Reset
 * * `config_change` - Config change
 */
export type BillingAlertEventKindEnumApi =
    (typeof BillingAlertEventKindEnumApi)[keyof typeof BillingAlertEventKindEnumApi]

export const BillingAlertEventKindEnumApi = {
    Check: 'check',
    Enable: 'enable',
    Disable: 'disable',
    Snooze: 'snooze',
    Unsnooze: 'unsnooze',
    Reset: 'reset',
    ConfigChange: 'config_change',
} as const

export interface BillingAlertEventApi {
    /** When it happened. */
    occurred_at: string
    /** check for a check that moved the alert's state or failed, else the change a person made.
     *
     * * `check` - Check
     * * `enable` - Enable
     * * `disable` - Disable
     * * `snooze` - Snooze
     * * `unsnooze` - Unsnooze
     * * `reset` - Reset
     * * `config_change` - Config change */
    kind: BillingAlertEventKindEnumApi
    /** The alert's state before it.
     *
     * * `not_firing` - Not firing
     * * `firing` - Firing
     * * `errored` - Errored
     * * `snoozed` - Snoozed
     * * `broken` - Broken */
    previous_state: BillingAlertConfigurationStateEnumApi
    /** The alert's state after it.
     *
     * * `not_firing` - Not firing
     * * `firing` - Firing
     * * `errored` - Errored
     * * `snoozed` - Snoozed
     * * `broken` - Broken */
    state: BillingAlertConfigurationStateEnumApi
    /**
     * The billing-period total in USD the check read. Null for a change or a failed check.
     * @nullable
     */
    value: number | null
    /**
     * Why the check failed. Null when it did not.
     * @nullable
     */
    error_message: string | null
}

export interface BillingAlertMuteApi {
    /**
     * When the mute ends: in the future and at most 30 days away. Null clears the mute. The alert keeps being checked while muted, but sends nothing.
     * @nullable
     */
    until: string | null
}

export interface ProductFeatureApi {
    key: string
    name: string
    description: string
    /** @nullable */
    unit?: string | null
    /** @nullable */
    limit?: number | null
    /** @nullable */
    note?: string | null
    is_plan_default?: boolean
    /** @nullable */
    entitlement_only?: boolean | null
    /** @nullable */
    category?: string | null
}

export interface BillingFeaturesApi {
    available_product_features: ProductFeatureApi[]
}

/**
 * * `month` - month
 * * `year` - year
 */
export type BillingPeriodIntervalEnumApi =
    (typeof BillingPeriodIntervalEnumApi)[keyof typeof BillingPeriodIntervalEnumApi]

export const BillingPeriodIntervalEnumApi = {
    Month: 'month',
    Year: 'year',
} as const

export interface BillingPeriodApi {
    current_period_start: string
    current_period_end: string
    interval: BillingPeriodIntervalEnumApi
}

/**
 * * `product` - Product
 * * `addon` - Addon
 */
export type CatalogKindEnumApi = (typeof CatalogKindEnumApi)[keyof typeof CatalogKindEnumApi]

export const CatalogKindEnumApi = {
    Product: 'product',
    Addon: 'addon',
} as const

export interface TierForecastApi {
    /** @nullable */
    up_to: number | null
    /** @nullable */
    projected_usage: number | null
    /** @nullable */
    projected_amount_usd: string | null
}

export interface ForecastItemApi {
    kind: CatalogKindEnumApi
    key: string
    /** @nullable */
    usage_key: string | null
    /** @nullable */
    projected_usage: number | null
    /** @nullable */
    projected_amount_usd: string | null
    /** @nullable */
    projected_amount_usd_with_limit?: string | null
    /** @nullable */
    tier_forecast: TierForecastApi[] | null
}

export interface ProductForecastApi {
    kind: CatalogKindEnumApi
    key: string
    /** @nullable */
    usage_key: string | null
    /** @nullable */
    projected_usage: number | null
    /** @nullable */
    projected_amount_usd: string | null
    /** @nullable */
    projected_amount_usd_with_limit?: string | null
    /** @nullable */
    tier_forecast: TierForecastApi[] | null
    addons: ForecastItemApi[]
}

export interface BillingForecastApi {
    billing_period: BillingPeriodApi | null
    /** @nullable */
    projected_total_amount_usd: string | null
    /** @nullable */
    projected_total_amount_usd_with_limit: string | null
    /** @nullable */
    projected_total_amount_usd_after_discount: string | null
    /** @nullable */
    projected_total_amount_usd_with_limit_after_discount: string | null
    products: ProductForecastApi[]
    computed_at: string
}

/**
 * * `open` - open
 * * `paid` - paid
 * * `uncollectible` - uncollectible
 * * `void` - void
 */
export type BillingInvoiceStatusEnumApi = (typeof BillingInvoiceStatusEnumApi)[keyof typeof BillingInvoiceStatusEnumApi]

export const BillingInvoiceStatusEnumApi = {
    Open: 'open',
    Paid: 'paid',
    Uncollectible: 'uncollectible',
    Void: 'void',
} as const

export interface BillingInvoiceApi {
    id: string
    /** @nullable */
    number: string | null
    status: BillingInvoiceStatusEnumApi
    /** @nullable */
    currency: string | null
    subtotal: string
    total: string
    amount_due: string
    amount_paid: string
    period_start: string
    period_end: string
    /** @nullable */
    created: string | null
    /** @nullable */
    due_date: string | null
}

export interface BillingInvoicesApi {
    /** @nullable */
    next: string | null
    /** @nullable */
    previous: string | null
    results: BillingInvoiceApi[]
}

export interface ProductLimitApi {
    key: string
    /** @nullable */
    limit_usd: number | null
    /** @nullable */
    next_period_limit_usd: number | null
    /** @nullable */
    spend_usd: string | null
    reached: boolean
}

export interface BillingLimitsApi {
    results: ProductLimitApi[]
}

export interface PriceTierApi {
    flat_amount_usd: string
    unit_amount_usd: string
    /** @nullable */
    up_to: number | null
}

export interface ProductPlanApi {
    product_key: string
    plan_key: string
    name: string
    description: string
    /** @nullable */
    image_url: string | null
    /** @nullable */
    docs_url: string | null
    /** @nullable */
    note: string | null
    /** @nullable */
    unit: string | null
    flat_rate: boolean
    /** @nullable */
    tiers: PriceTierApi[] | null
    /** @nullable */
    free_allocation: number | null
    features: ProductFeatureApi[]
    /** @nullable */
    included_if: string | null
    /** @nullable */
    contact_support: boolean | null
    /** @nullable */
    unit_amount_usd: string | null
    current_plan: boolean
    /** @nullable */
    initial_billing_limit?: number | null
}

export interface ProductBaseFeatureApi {
    key: string
    name: string
    description: string
    images?: unknown
    /** @nullable */
    icon_key?: string | null
    /** @nullable */
    type?: string | null
    /** @nullable */
    category?: string | null
}

export interface ProductTrialConfigApi {
    length: number
}

export interface BillingAddonApi {
    kind: CatalogKindEnumApi
    key: string
    /** @nullable */
    usage_key: string | null
    name: string
    description: string
    /** @nullable */
    price_description: string | null
    /** @nullable */
    icon_key: string | null
    /** @nullable */
    image_url: string | null
    /** @nullable */
    docs_url: string | null
    /** @nullable */
    subscribed: boolean | null
    inclusion_only: boolean
    /** @nullable */
    contact_support: boolean | null
    /** @nullable */
    legacy_product: boolean | null
    /** @nullable */
    free_allocation: number | null
    /** @nullable */
    usage_limit: number | null
    /** @nullable */
    unit: string | null
    /** @nullable */
    display_unit: string | null
    /** @nullable */
    display_decimals: number | null
    /** @nullable */
    display_divisor: number | null
    tiered: boolean
    /** @nullable */
    unit_amount_usd: string | null
    /** @nullable */
    tiers: PriceTierApi[] | null
    plans?: ProductPlanApi[]
    features: ProductBaseFeatureApi[]
    trial: ProductTrialConfigApi | null
    included_with_main_product: boolean
    /** @nullable */
    included_if: string | null
    /** @nullable */
    default_unit_amount_usd: string | null
}

export interface BillingProductApi {
    kind: CatalogKindEnumApi
    key: string
    /** @nullable */
    usage_key: string | null
    name: string
    description: string
    /** @nullable */
    price_description: string | null
    /** @nullable */
    icon_key: string | null
    /** @nullable */
    image_url: string | null
    /** @nullable */
    docs_url: string | null
    /** @nullable */
    subscribed: boolean | null
    inclusion_only: boolean
    /** @nullable */
    contact_support: boolean | null
    /** @nullable */
    legacy_product: boolean | null
    /** @nullable */
    free_allocation: number | null
    /** @nullable */
    usage_limit: number | null
    /** @nullable */
    unit: string | null
    /** @nullable */
    display_unit: string | null
    /** @nullable */
    display_decimals: number | null
    /** @nullable */
    display_divisor: number | null
    tiered: boolean
    /** @nullable */
    unit_amount_usd: string | null
    /** @nullable */
    tiers: PriceTierApi[] | null
    plans?: ProductPlanApi[]
    features: ProductBaseFeatureApi[]
    trial: ProductTrialConfigApi | null
    /** @nullable */
    headline: string | null
    /** @nullable */
    screenshot_url: string | null
    addons: BillingAddonApi[]
}

export interface BillingProductsApi {
    results: BillingProductApi[]
}

export interface BillingProductsSummaryAddonApi {
    /** The add-on key. */
    key: string
    /** The add-on name, as the billing page shows it. */
    name: string
    /** What the add-on does. */
    description: string
    /**
     * Whether the organization subscribes to the add-on.
     * @nullable
     */
    subscribed: boolean | null
}

export interface BillingProductsSummaryFeatureApi {
    /** The feature key. */
    key: string
    /** The feature name, as the billing page shows it. */
    name: string
    /** Whether the feature is available to the organization, trials and overrides included. */
    included: boolean
    /** The add-ons of this product that carry the feature. Empty when only the product carries it. */
    addon_keys: string[]
}

export interface BillingProductsSummaryProductApi {
    /** The product key. Pass it to the product route for prices and plans. */
    key: string
    /** The product name, as the billing page shows it. */
    name: string
    /** What the product does. */
    description: string
    /**
     * Whether the organization subscribes to the product. Null for an inclusion-only product that carries no price of its own, such as Platform and support, where the plan the organization is on is what counts.
     * @nullable
     */
    subscribed: boolean | null
    /** The product's add-ons. */
    addons: BillingProductsSummaryAddonApi[]
    /** The features the product and its add-ons carry, each one listed once. */
    features: BillingProductsSummaryFeatureApi[]
}

export interface BillingProductsSummaryApi {
    /** Every product, add-ons included. */
    results: BillingProductsSummaryProductApi[]
}

export interface BillingProjectApi {
    id: number
    /**
     * The project's name, or null when the organization deleted the project after it reported usage.
     * @nullable
     */
    name: string | null
    deleted: boolean
}

export interface BillingProjectsApi {
    count: number
    /** @nullable */
    next: string | null
    /** @nullable */
    previous: string | null
    results: BillingProjectApi[]
}

export interface TierSpendApi {
    /** @nullable */
    up_to: number | null
    /** @nullable */
    current_amount_usd: string | null
}

export interface SpendItemApi {
    kind: CatalogKindEnumApi
    key: string
    /** @nullable */
    usage_key: string | null
    /** @nullable */
    current_amount_usd: string | null
    /** @nullable */
    current_amount_usd_before_addons?: string | null
    /** @nullable */
    tier_spend: TierSpendApi[] | null
}

export interface ProductSpendApi {
    kind: CatalogKindEnumApi
    key: string
    /** @nullable */
    usage_key: string | null
    /** @nullable */
    current_amount_usd: string | null
    /** @nullable */
    current_amount_usd_before_addons?: string | null
    /** @nullable */
    tier_spend: TierSpendApi[] | null
    addons: SpendItemApi[]
}

export interface BillingSpendSummaryApi {
    billing_period: BillingPeriodApi | null
    /** @nullable */
    usage_reported_through: string | null
    /** @nullable */
    current_total_amount_usd: string | null
    /** @nullable */
    current_total_amount_usd_after_discount: string | null
    products: ProductSpendApi[]
}

export interface PaginatedBillingSpendTimeSeriesListApi {
    count: number
    /** @nullable */
    next: string | null
    /** @nullable */
    previous: string | null
    results: BillingTimeSeriesPointApi[]
    /** Usage dates (YYYY-MM-DD) in the requested range where the organization's known reported billing-period assignment changes. These dates can differ from subscription renewal dates. Organization-wide, even on filtered or project-scoped responses, and independent of interval and pagination. An empty or omitted list does not establish whether a renewal occurred. */
    pricing_reset_dates?: string[]
}

/**
 * * `stripe` - stripe
 * * `vercel` - vercel
 */
export type BillingProviderEnumApi = (typeof BillingProviderEnumApi)[keyof typeof BillingProviderEnumApi]

export const BillingProviderEnumApi = {
    Stripe: 'stripe',
    Vercel: 'vercel',
} as const

export interface TrialApi {
    type: string
    status: string
    target: string
    /** @nullable */
    expires_at: string | null
}

export interface LicenseApi {
    plan: string
}

export interface BillingSubscriptionApi {
    /** @nullable */
    customer_id: string | null
    has_active_subscription: boolean
    /** @nullable */
    subscription_level: string | null
    /** @nullable */
    billing_plan: string | null
    billing_provider: BillingProviderEnumApi | null
    is_annual_plan_customer: boolean
    billing_period: BillingPeriodApi | null
    trial: TrialApi | null
    /** @nullable */
    free_trial_until: string | null
    /** @nullable */
    discount_percent: number | null
    /** @nullable */
    discount_amount_usd: string | null
    /** @nullable */
    amount_off_expires_at: string | null
    /** @nullable */
    startup_program_label: string | null
    /** @nullable */
    startup_program_label_previous: string | null
    billing_portal_url: string
    invoices_url?: string
    license: LicenseApi
    /** Set when a provisioning partner pays for this organization and the organization has no Stripe customer of its own. Self-serve subscription and payment changes are refused while it is set. Null otherwise. */
    billing_managed_by_partner: BillingManagedByPartnerApi | null
}

export interface UsageKeySummaryApi {
    usage_key: string
    /** @nullable */
    usage: number | null
    /** @nullable */
    limit: number | null
    /** @nullable */
    todays_usage?: number | null
    /** @nullable */
    quota_limited_until: string | null
    /** @nullable */
    quota_limiting_suspended_until: string | null
}

export interface TierUsageApi {
    /** @nullable */
    up_to: number | null
    current_usage: number
}

export interface UsageItemApi {
    kind: CatalogKindEnumApi
    key: string
    /** @nullable */
    usage_key: string | null
    current_usage: number
    /** @nullable */
    usage_limit: number | null
    has_exceeded_limit: boolean
    usage_ratio: number
    /** @nullable */
    tier_usage: TierUsageApi[] | null
}

export interface ProductUsageApi {
    kind: CatalogKindEnumApi
    key: string
    /** @nullable */
    usage_key: string | null
    current_usage: number
    /** @nullable */
    usage_limit: number | null
    has_exceeded_limit: boolean
    usage_ratio: number
    /** @nullable */
    tier_usage: TierUsageApi[] | null
    addons: UsageItemApi[]
}

export interface BillingUsageSummaryApi {
    billing_period: BillingPeriodApi | null
    /** @nullable */
    usage_reported_through: string | null
    usage_summary: UsageKeySummaryApi[]
    products: ProductUsageApi[]
}

/**
 * A usage status item as the project routes serve it, without the limit.
 */
export interface UsageStatusItemApi {
    kind: CatalogKindEnumApi
    key: string
    /** @nullable */
    usage_key: string | null
    has_exceeded_limit: boolean
    approaching_limit: boolean
    /** @nullable */
    quota_limited_until: string | null
    /** @nullable */
    quota_limiting_suspended_until: string | null
    /** @nullable */
    usage_limit: number | null
}

/**
 * A usage status item as the project routes serve it, without the limit.
 */
export interface ProductUsageStatusApi {
    kind: CatalogKindEnumApi
    key: string
    /** @nullable */
    usage_key: string | null
    has_exceeded_limit: boolean
    approaching_limit: boolean
    /** @nullable */
    quota_limited_until: string | null
    /** @nullable */
    quota_limiting_suspended_until: string | null
    /** @nullable */
    usage_limit: number | null
    addons: UsageStatusItemApi[]
}

export interface BillingUsageStatusApi {
    billing_period: BillingPeriodApi | null
    /** @nullable */
    usage_reported_through: string | null
    products: ProductUsageStatusApi[]
}

export interface PaginatedBillingTimeSeriesPointListApi {
    count: number
    /** @nullable */
    next: string | null
    /** @nullable */
    previous: string | null
    results: BillingTimeSeriesPointApi[]
}

export interface ProjectUsageItemApi {
    /** The usage counter, as the usage series names it. */
    usage_key: string
    /** The counter's display name. */
    name: string
    /** The project's usage of the counter so far this billing period. */
    usage: number
}

export interface ProjectUsageSummaryApi {
    /** The billing period the usage covers. An organization without a subscription has a rolling 30-day period. Null when billing returns no period, and the usage then covers the current calendar month in UTC. */
    billing_period: BillingPeriodApi | null
    /** One entry per usage counter the project reported. */
    results: ProjectUsageItemApi[]
}

/**
 * A usage status item as the project routes serve it, without the limit.
 */
export interface ProjectUsageStatusItemApi {
    kind: CatalogKindEnumApi
    key: string
    /** @nullable */
    usage_key: string | null
    has_exceeded_limit: boolean
    approaching_limit: boolean
    /** @nullable */
    quota_limited_until: string | null
    /** @nullable */
    quota_limiting_suspended_until: string | null
}

/**
 * A usage status item as the project routes serve it, without the limit.
 */
export interface ProjectProductUsageStatusApi {
    kind: CatalogKindEnumApi
    key: string
    /** @nullable */
    usage_key: string | null
    has_exceeded_limit: boolean
    approaching_limit: boolean
    /** @nullable */
    quota_limited_until: string | null
    /** @nullable */
    quota_limiting_suspended_until: string | null
    addons: ProjectUsageStatusItemApi[]
}

export interface ProjectBillingUsageStatusApi {
    billing_period: BillingPeriodApi | null
    /** @nullable */
    usage_reported_through: string | null
    products: ProjectProductUsageStatusApi[]
}

export type BillingListParams = {
    /**
     * Whether to include usage forecasting.
     * @nullable
     */
    include_forecasting?: boolean | null
    /**
     * Explicit organization to refresh after payment.
     */
    organization_id?: string
}

export type BillingGetInvoicesRetrieveParams = {
    /**
     * Stripe invoice status to count, for example `open` or `uncollectible`.
     * @minLength 1
     */
    status?: string
}

export type BillingSpendRetrieveParams = {
    /**
     * The `next` cursor from the previous page. Opaque. Ignored without page_size.
     * @maxLength 512
     * @nullable
     */
    after?: string | null
    /**
     * JSON-encoded array of breakdown dimensions. Valid values are "type" and "team", for example ["type","team"]. Omit for a single aggregate series.
     * @nullable
     */
    breakdowns?: string | null
    /**
     * End date (YYYY-MM-DD, UTC), inclusive. Defaults to yesterday if both dates are omitted, or today if only start_date is provided.
     * @nullable
     */
    end_date?: string | null
    /**
     * @nullable
     */
    interval?: string | null
    /**
     * Return at most this many series, ranked by total, with a `next` cursor for the page after. A caller that pages never approaches the size this endpoint refuses oversized breakdowns at. Requires a project breakdown.
     * @minimum 1
     * @maximum 1000
     * @nullable
     */
    page_size?: number | null
    /**
     * Start date (YYYY-MM-DD, UTC), or "all" for 2020-01-01. If both dates are omitted, defaults to 30 days ago.
     * @nullable
     */
    start_date?: string | null
    /**
     * JSON-encoded array of numeric team/project IDs to filter on, for example [1,2]. Omit for all projects available to the caller. Full billing-access callers can read all organization projects; member read-only callers are limited to visible projects and any project scope on their token.
     * @nullable
     */
    team_ids?: string | null
    /**
     * With a project breakdown, return only this many highest-usage projects and fold the rest into a single 'all other projects' series, so the totals still reconcile. Omit it to get every project.
     * @minimum 1
     * @maximum 200
     * @nullable
     */
    top_projects?: number | null
    /**
     * JSON-encoded array of usage type identifiers to filter on. Valid values: event_count_in_period, exceptions_captured_in_period, recording_count_in_period, rows_synced_in_period, free_historical_rows_synced_in_period, survey_responses_count_in_period, mobile_recording_count_in_period, mobile_billable_recording_count_in_period, billable_feature_flag_requests_count_in_period, enhanced_persons_event_count_in_period, ai_event_count_in_period, cdp_billable_invocations_in_period, rows_exported_in_period, ai_credits_used_in_period, signals_credits_used_in_period, signals_spend_credits_used_in_period, posthog_code_credits_used_in_period, posthog_code_token_credits_used_in_period, sandbox_compute_credits_used_in_period, sandbox_compute_cpu_millicore_seconds_in_period, sandbox_compute_memory_mib_seconds_in_period, workflow_emails_sent_in_period, workflow_billable_invocations_in_period, logs_and_traces_mb_in_period, logs_mb_in_period, apm_tracing_mb_in_period, logs_retention_30d_mb_in_period, logs_retention_mb_days_in_period, replay_vision_credits_used_in_period, mcp_event_count_in_period, data_pipelines, group_analytics. E.g. ["event_count_in_period","recording_count_in_period"]. Omit for all types.
     * @nullable
     */
    usage_types?: string | null
}

export type BillingSpendExportRetrieveParams = {
    /**
     * The `next` cursor from the previous page. Opaque. Ignored without page_size.
     * @maxLength 512
     * @nullable
     */
    after?: string | null
    /**
     * JSON-encoded array of breakdown dimensions. Valid values are "type" and "team", for example ["type","team"]. Omit for a single aggregate series.
     * @nullable
     */
    breakdowns?: string | null
    /**
     * End date (YYYY-MM-DD, UTC), inclusive. Defaults to yesterday if both dates are omitted, or today if only start_date is provided.
     * @nullable
     */
    end_date?: string | null
    /**
     * @nullable
     */
    interval?: string | null
    /**
     * Return at most this many series, ranked by total, with a `next` cursor for the page after. A caller that pages never approaches the size this endpoint refuses oversized breakdowns at. Requires a project breakdown.
     * @minimum 1
     * @maximum 1000
     * @nullable
     */
    page_size?: number | null
    /**
     * Start date (YYYY-MM-DD, UTC), or "all" for 2020-01-01. If both dates are omitted, defaults to 30 days ago.
     * @nullable
     */
    start_date?: string | null
    /**
     * JSON-encoded array of numeric team/project IDs to filter on, for example [1,2]. Omit for all projects available to the caller. Full billing-access callers can read all organization projects; member read-only callers are limited to visible projects and any project scope on their token.
     * @nullable
     */
    team_ids?: string | null
    /**
     * With a project breakdown, return only this many highest-usage projects and fold the rest into a single 'all other projects' series, so the totals still reconcile. Omit it to get every project.
     * @minimum 1
     * @maximum 200
     * @nullable
     */
    top_projects?: number | null
    /**
     * JSON-encoded array of usage type identifiers to filter on. Valid values: event_count_in_period, exceptions_captured_in_period, recording_count_in_period, rows_synced_in_period, free_historical_rows_synced_in_period, survey_responses_count_in_period, mobile_recording_count_in_period, mobile_billable_recording_count_in_period, billable_feature_flag_requests_count_in_period, enhanced_persons_event_count_in_period, ai_event_count_in_period, cdp_billable_invocations_in_period, rows_exported_in_period, ai_credits_used_in_period, signals_credits_used_in_period, signals_spend_credits_used_in_period, posthog_code_credits_used_in_period, posthog_code_token_credits_used_in_period, sandbox_compute_credits_used_in_period, sandbox_compute_cpu_millicore_seconds_in_period, sandbox_compute_memory_mib_seconds_in_period, workflow_emails_sent_in_period, workflow_billable_invocations_in_period, logs_and_traces_mb_in_period, logs_mb_in_period, apm_tracing_mb_in_period, logs_retention_30d_mb_in_period, logs_retention_mb_days_in_period, replay_vision_credits_used_in_period, mcp_event_count_in_period, data_pipelines, group_analytics. E.g. ["event_count_in_period","recording_count_in_period"]. Omit for all types.
     * @nullable
     */
    usage_types?: string | null
}

export type BillingUsageRetrieveParams = {
    /**
     * The `next` cursor from the previous page. Opaque. Ignored without page_size.
     * @maxLength 512
     * @nullable
     */
    after?: string | null
    /**
     * JSON-encoded array of breakdown dimensions. Valid values are "type" and "team", for example ["type","team"]. Omit for a single aggregate series.
     * @nullable
     */
    breakdowns?: string | null
    /**
     * End date (YYYY-MM-DD, UTC), inclusive. Defaults to yesterday if both dates are omitted, or today if only start_date is provided.
     * @nullable
     */
    end_date?: string | null
    /**
     * @nullable
     */
    interval?: string | null
    /**
     * Return at most this many series, ranked by total, with a `next` cursor for the page after. A caller that pages never approaches the size this endpoint refuses oversized breakdowns at. Requires a project breakdown.
     * @minimum 1
     * @maximum 1000
     * @nullable
     */
    page_size?: number | null
    /**
     * Start date (YYYY-MM-DD, UTC), or "all" for 2020-01-01. If both dates are omitted, defaults to 30 days ago.
     * @nullable
     */
    start_date?: string | null
    /**
     * JSON-encoded array of numeric team/project IDs to filter on, for example [1,2]. Omit for all projects available to the caller. Full billing-access callers can read all organization projects; member read-only callers are limited to visible projects and any project scope on their token.
     * @nullable
     */
    team_ids?: string | null
    /**
     * With a project breakdown, return only this many highest-usage projects and fold the rest into a single 'all other projects' series, so the totals still reconcile. Omit it to get every project.
     * @minimum 1
     * @maximum 200
     * @nullable
     */
    top_projects?: number | null
    /**
     * JSON-encoded array of usage type identifiers to filter on. Valid values: event_count_in_period, exceptions_captured_in_period, recording_count_in_period, rows_synced_in_period, free_historical_rows_synced_in_period, survey_responses_count_in_period, mobile_recording_count_in_period, mobile_billable_recording_count_in_period, billable_feature_flag_requests_count_in_period, enhanced_persons_event_count_in_period, ai_event_count_in_period, cdp_billable_invocations_in_period, rows_exported_in_period, ai_credits_used_in_period, signals_credits_used_in_period, signals_spend_credits_used_in_period, posthog_code_credits_used_in_period, posthog_code_token_credits_used_in_period, sandbox_compute_credits_used_in_period, sandbox_compute_cpu_millicore_seconds_in_period, sandbox_compute_memory_mib_seconds_in_period, workflow_emails_sent_in_period, workflow_billable_invocations_in_period, logs_and_traces_mb_in_period, logs_mb_in_period, apm_tracing_mb_in_period, logs_retention_30d_mb_in_period, logs_retention_mb_days_in_period, replay_vision_credits_used_in_period, mcp_event_count_in_period, data_pipelines, group_analytics. E.g. ["event_count_in_period","recording_count_in_period"]. Omit for all types.
     * @nullable
     */
    usage_types?: string | null
}

export type BillingUsageExportRetrieveParams = {
    /**
     * The `next` cursor from the previous page. Opaque. Ignored without page_size.
     * @maxLength 512
     * @nullable
     */
    after?: string | null
    /**
     * JSON-encoded array of breakdown dimensions. Valid values are "type" and "team", for example ["type","team"]. Omit for a single aggregate series.
     * @nullable
     */
    breakdowns?: string | null
    /**
     * End date (YYYY-MM-DD, UTC), inclusive. Defaults to yesterday if both dates are omitted, or today if only start_date is provided.
     * @nullable
     */
    end_date?: string | null
    /**
     * @nullable
     */
    interval?: string | null
    /**
     * Return at most this many series, ranked by total, with a `next` cursor for the page after. A caller that pages never approaches the size this endpoint refuses oversized breakdowns at. Requires a project breakdown.
     * @minimum 1
     * @maximum 1000
     * @nullable
     */
    page_size?: number | null
    /**
     * Start date (YYYY-MM-DD, UTC), or "all" for 2020-01-01. If both dates are omitted, defaults to 30 days ago.
     * @nullable
     */
    start_date?: string | null
    /**
     * JSON-encoded array of numeric team/project IDs to filter on, for example [1,2]. Omit for all projects available to the caller. Full billing-access callers can read all organization projects; member read-only callers are limited to visible projects and any project scope on their token.
     * @nullable
     */
    team_ids?: string | null
    /**
     * With a project breakdown, return only this many highest-usage projects and fold the rest into a single 'all other projects' series, so the totals still reconcile. Omit it to get every project.
     * @minimum 1
     * @maximum 200
     * @nullable
     */
    top_projects?: number | null
    /**
     * JSON-encoded array of usage type identifiers to filter on. Valid values: event_count_in_period, exceptions_captured_in_period, recording_count_in_period, rows_synced_in_period, free_historical_rows_synced_in_period, survey_responses_count_in_period, mobile_recording_count_in_period, mobile_billable_recording_count_in_period, billable_feature_flag_requests_count_in_period, enhanced_persons_event_count_in_period, ai_event_count_in_period, cdp_billable_invocations_in_period, rows_exported_in_period, ai_credits_used_in_period, signals_credits_used_in_period, signals_spend_credits_used_in_period, posthog_code_credits_used_in_period, posthog_code_token_credits_used_in_period, sandbox_compute_credits_used_in_period, sandbox_compute_cpu_millicore_seconds_in_period, sandbox_compute_memory_mib_seconds_in_period, workflow_emails_sent_in_period, workflow_billable_invocations_in_period, logs_and_traces_mb_in_period, logs_mb_in_period, apm_tracing_mb_in_period, logs_retention_30d_mb_in_period, logs_retention_mb_days_in_period, replay_vision_credits_used_in_period, mcp_event_count_in_period, data_pipelines, group_analytics. E.g. ["event_count_in_period","recording_count_in_period"]. Omit for all types.
     * @nullable
     */
    usage_types?: string | null
}

export type BillingOrganizationListParams = {
    /**
     * Whether to include usage forecasting.
     * @nullable
     */
    include_forecasting?: boolean | null
    /**
     * Explicit organization to refresh after payment.
     */
    organization_id?: string
}

export type BillingAlertsListParams = {
    /**
     * Number of results to return per page.
     * @maximum 100
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type BillingOrganizationGetInvoicesRetrieveParams = {
    /**
     * Stripe invoice status to count, for example `open` or `uncollectible`.
     * @minLength 1
     */
    status?: string
}

export type BillingInvoicesListParams = {
    /**
     * The cursor from a previous page.
     * @minLength 1
     */
    cursor?: string
    /**
     * Invoices per page.
     * @minimum 1
     * @maximum 100
     */
    limit?: number
    /**
     * Only invoices in this state.
     *
     * * `open` - open
     * * `paid` - paid
     * * `uncollectible` - uncollectible
     * * `void` - void
     * @minLength 1
     */
    status?: BillingInvoicesListStatus
}

export type BillingInvoicesListStatus = (typeof BillingInvoicesListStatus)[keyof typeof BillingInvoicesListStatus]

export const BillingInvoicesListStatus = {
    Open: 'open',
    Paid: 'paid',
    Uncollectible: 'uncollectible',
    Void: 'void',
} as const

export type BillingProductsListParams = {
    /**
     * Add the `plans` list to each product and add-on. Most of the payload.
     */
    include_plans?: boolean
}

export type BillingProductsRetrieveParams = {
    /**
     * Add the `plans` list to each product and add-on. Most of the payload.
     */
    include_plans?: boolean
}

export type BillingSpendExportDownloadParams = {
    /**
     * JSON-encoded array of breakdown dimensions. Valid values are "type" and "team", for example ["type","team"]. Omit for a single aggregate series.
     * @nullable
     */
    breakdowns?: string | null
    /**
     * End date (YYYY-MM-DD, UTC), inclusive. Defaults to yesterday if both dates are omitted, or today if only start_date is provided.
     * @nullable
     */
    end_date?: string | null
    /**
     * @nullable
     */
    interval?: string | null
    /**
     * Start date (YYYY-MM-DD, UTC), or "all" for 2020-01-01. If both dates are omitted, defaults to 30 days ago.
     * @nullable
     */
    start_date?: string | null
    /**
     * JSON-encoded array of numeric team/project IDs to filter on, for example [1,2]. Omit for all projects available to the caller. Full billing-access callers can read all organization projects; member read-only callers are limited to visible projects and any project scope on their token.
     * @nullable
     */
    team_ids?: string | null
    /**
     * With a project breakdown, return only this many highest-usage projects and fold the rest into a single 'all other projects' series, so the totals still reconcile. Omit it to get every project.
     * @minimum 1
     * @maximum 200
     * @nullable
     */
    top_projects?: number | null
    /**
     * JSON-encoded array of usage type identifiers to filter on. Valid values: event_count_in_period, exceptions_captured_in_period, recording_count_in_period, rows_synced_in_period, free_historical_rows_synced_in_period, survey_responses_count_in_period, mobile_recording_count_in_period, mobile_billable_recording_count_in_period, billable_feature_flag_requests_count_in_period, enhanced_persons_event_count_in_period, ai_event_count_in_period, cdp_billable_invocations_in_period, rows_exported_in_period, ai_credits_used_in_period, signals_credits_used_in_period, signals_spend_credits_used_in_period, posthog_code_credits_used_in_period, posthog_code_token_credits_used_in_period, sandbox_compute_credits_used_in_period, sandbox_compute_cpu_millicore_seconds_in_period, sandbox_compute_memory_mib_seconds_in_period, workflow_emails_sent_in_period, workflow_billable_invocations_in_period, logs_and_traces_mb_in_period, logs_mb_in_period, apm_tracing_mb_in_period, logs_retention_30d_mb_in_period, logs_retention_mb_days_in_period, replay_vision_credits_used_in_period, mcp_event_count_in_period, data_pipelines, group_analytics. E.g. ["event_count_in_period","recording_count_in_period"]. Omit for all types.
     * @nullable
     */
    usage_types?: string | null
}

export type BillingSpendTimeseriesRetrieveParams = {
    /**
     * JSON-encoded array of breakdown dimensions. Valid values are "type" and "team", for example ["type","team"]. Omit for a single aggregate series.
     * @nullable
     */
    breakdowns?: string | null
    /**
     * The cursor from a previous page's `next` link. Opaque. Ignored without `limit`.
     * @maxLength 512
     * @nullable
     */
    cursor?: string | null
    /**
     * End date (YYYY-MM-DD, UTC), inclusive. Defaults to yesterday if both dates are omitted, or today if only start_date is provided.
     * @nullable
     */
    end_date?: string | null
    /**
     * @nullable
     */
    interval?: string | null
    /**
     * Series per page, ranked by total, with a `next` link for the page after. Requires a project breakdown and is ignored without one. Omit it to get every series at once.
     * @minimum 1
     * @maximum 1000
     * @nullable
     */
    limit?: number | null
    /**
     * Start date (YYYY-MM-DD, UTC), or "all" for 2020-01-01. If both dates are omitted, defaults to 30 days ago.
     * @nullable
     */
    start_date?: string | null
    /**
     * JSON-encoded array of numeric team/project IDs to filter on, for example [1,2]. Omit for all projects available to the caller. Full billing-access callers can read all organization projects; member read-only callers are limited to visible projects and any project scope on their token.
     * @nullable
     */
    team_ids?: string | null
    /**
     * With a project breakdown, return only this many highest-usage projects and fold the rest into a single 'all other projects' series, so the totals still reconcile. Omit it to get every project.
     * @minimum 1
     * @maximum 200
     * @nullable
     */
    top_projects?: number | null
    /**
     * JSON-encoded array of usage type identifiers to filter on. Valid values: event_count_in_period, exceptions_captured_in_period, recording_count_in_period, rows_synced_in_period, free_historical_rows_synced_in_period, survey_responses_count_in_period, mobile_recording_count_in_period, mobile_billable_recording_count_in_period, billable_feature_flag_requests_count_in_period, enhanced_persons_event_count_in_period, ai_event_count_in_period, cdp_billable_invocations_in_period, rows_exported_in_period, ai_credits_used_in_period, signals_credits_used_in_period, signals_spend_credits_used_in_period, posthog_code_credits_used_in_period, posthog_code_token_credits_used_in_period, sandbox_compute_credits_used_in_period, sandbox_compute_cpu_millicore_seconds_in_period, sandbox_compute_memory_mib_seconds_in_period, workflow_emails_sent_in_period, workflow_billable_invocations_in_period, logs_and_traces_mb_in_period, logs_mb_in_period, apm_tracing_mb_in_period, logs_retention_30d_mb_in_period, logs_retention_mb_days_in_period, replay_vision_credits_used_in_period, mcp_event_count_in_period, data_pipelines, group_analytics. E.g. ["event_count_in_period","recording_count_in_period"]. Omit for all types.
     * @nullable
     */
    usage_types?: string | null
}

export type BillingUsageExportDownloadParams = {
    /**
     * JSON-encoded array of breakdown dimensions. Omit it for one series across the whole organization. Pass `["type"]` for a series per product. Pass `["type","team"]` for a series per product per project. To break usage down by project, pass `"type"` with `"team"`: billing counts usage per product, and the counts do not add up across products.
     * @nullable
     */
    breakdowns?: string | null
    /**
     * End date (YYYY-MM-DD, UTC), inclusive. Defaults to yesterday if both dates are omitted, or today if only start_date is provided.
     * @nullable
     */
    end_date?: string | null
    /**
     * @nullable
     */
    interval?: string | null
    /**
     * Start date (YYYY-MM-DD, UTC), or "all" for 2020-01-01. If both dates are omitted, defaults to 30 days ago.
     * @nullable
     */
    start_date?: string | null
    /**
     * JSON-encoded array of numeric team/project IDs to filter on, for example [1,2]. Omit for all projects available to the caller. Full billing-access callers can read all organization projects; member read-only callers are limited to visible projects and any project scope on their token.
     * @nullable
     */
    team_ids?: string | null
    /**
     * With a project breakdown, return only this many highest-usage projects and fold the rest into a single 'all other projects' series, so the totals still reconcile. Omit it to get every project.
     * @minimum 1
     * @maximum 200
     * @nullable
     */
    top_projects?: number | null
    /**
     * JSON-encoded array of usage type identifiers to filter on. Valid values: event_count_in_period, exceptions_captured_in_period, recording_count_in_period, rows_synced_in_period, free_historical_rows_synced_in_period, survey_responses_count_in_period, mobile_recording_count_in_period, mobile_billable_recording_count_in_period, billable_feature_flag_requests_count_in_period, enhanced_persons_event_count_in_period, ai_event_count_in_period, cdp_billable_invocations_in_period, rows_exported_in_period, ai_credits_used_in_period, signals_credits_used_in_period, signals_spend_credits_used_in_period, posthog_code_credits_used_in_period, posthog_code_token_credits_used_in_period, sandbox_compute_credits_used_in_period, sandbox_compute_cpu_millicore_seconds_in_period, sandbox_compute_memory_mib_seconds_in_period, workflow_emails_sent_in_period, workflow_billable_invocations_in_period, logs_and_traces_mb_in_period, logs_mb_in_period, apm_tracing_mb_in_period, logs_retention_30d_mb_in_period, logs_retention_mb_days_in_period, replay_vision_credits_used_in_period, mcp_event_count_in_period, data_pipelines, group_analytics. E.g. ["event_count_in_period","recording_count_in_period"]. Omit for all types.
     * @nullable
     */
    usage_types?: string | null
}

export type BillingUsageTimeseriesRetrieveParams = {
    /**
     * JSON-encoded array of breakdown dimensions. Omit it for one series across the whole organization. Pass `["type"]` for a series per product. Pass `["type","team"]` for a series per product per project. To break usage down by project, pass `"type"` with `"team"`: billing counts usage per product, and the counts do not add up across products.
     * @nullable
     */
    breakdowns?: string | null
    /**
     * The cursor from a previous page's `next` link. Opaque. Ignored without `limit`.
     * @maxLength 512
     * @nullable
     */
    cursor?: string | null
    /**
     * End date (YYYY-MM-DD, UTC), inclusive. Defaults to yesterday if both dates are omitted, or today if only start_date is provided.
     * @nullable
     */
    end_date?: string | null
    /**
     * @nullable
     */
    interval?: string | null
    /**
     * Series per page, ranked by total, with a `next` link for the page after. Requires a project breakdown and is ignored without one. Omit it to get every series at once.
     * @minimum 1
     * @maximum 1000
     * @nullable
     */
    limit?: number | null
    /**
     * Start date (YYYY-MM-DD, UTC), or "all" for 2020-01-01. If both dates are omitted, defaults to 30 days ago.
     * @nullable
     */
    start_date?: string | null
    /**
     * JSON-encoded array of numeric team/project IDs to filter on, for example [1,2]. Omit for all projects available to the caller. Full billing-access callers can read all organization projects; member read-only callers are limited to visible projects and any project scope on their token.
     * @nullable
     */
    team_ids?: string | null
    /**
     * With a project breakdown, return only this many highest-usage projects and fold the rest into a single 'all other projects' series, so the totals still reconcile. Omit it to get every project.
     * @minimum 1
     * @maximum 200
     * @nullable
     */
    top_projects?: number | null
    /**
     * JSON-encoded array of usage type identifiers to filter on. Valid values: event_count_in_period, exceptions_captured_in_period, recording_count_in_period, rows_synced_in_period, free_historical_rows_synced_in_period, survey_responses_count_in_period, mobile_recording_count_in_period, mobile_billable_recording_count_in_period, billable_feature_flag_requests_count_in_period, enhanced_persons_event_count_in_period, ai_event_count_in_period, cdp_billable_invocations_in_period, rows_exported_in_period, ai_credits_used_in_period, signals_credits_used_in_period, signals_spend_credits_used_in_period, posthog_code_credits_used_in_period, posthog_code_token_credits_used_in_period, sandbox_compute_credits_used_in_period, sandbox_compute_cpu_millicore_seconds_in_period, sandbox_compute_memory_mib_seconds_in_period, workflow_emails_sent_in_period, workflow_billable_invocations_in_period, logs_and_traces_mb_in_period, logs_mb_in_period, apm_tracing_mb_in_period, logs_retention_30d_mb_in_period, logs_retention_mb_days_in_period, replay_vision_credits_used_in_period, mcp_event_count_in_period, data_pipelines, group_analytics. E.g. ["event_count_in_period","recording_count_in_period"]. Omit for all types.
     * @nullable
     */
    usage_types?: string | null
}

export type BillingProjectSpendExportDownloadParams = {
    /**
     * JSON-encoded array of breakdown dimensions. Omit it for one series across the project. Pass `["type"]` for a series per product.
     * @nullable
     */
    breakdowns?: string | null
    /**
     * End date (YYYY-MM-DD, UTC), inclusive. Defaults to yesterday if both dates are omitted, or today if only start_date is provided.
     * @nullable
     */
    end_date?: string | null
    /**
     * @nullable
     */
    interval?: string | null
    /**
     * Start date (YYYY-MM-DD, UTC), or "all" for 2020-01-01. If both dates are omitted, defaults to 30 days ago.
     * @nullable
     */
    start_date?: string | null
    /**
     * JSON-encoded array of usage type identifiers to filter on. Valid values: event_count_in_period, exceptions_captured_in_period, recording_count_in_period, rows_synced_in_period, free_historical_rows_synced_in_period, survey_responses_count_in_period, mobile_recording_count_in_period, mobile_billable_recording_count_in_period, billable_feature_flag_requests_count_in_period, enhanced_persons_event_count_in_period, ai_event_count_in_period, cdp_billable_invocations_in_period, rows_exported_in_period, ai_credits_used_in_period, signals_credits_used_in_period, signals_spend_credits_used_in_period, posthog_code_credits_used_in_period, posthog_code_token_credits_used_in_period, sandbox_compute_credits_used_in_period, sandbox_compute_cpu_millicore_seconds_in_period, sandbox_compute_memory_mib_seconds_in_period, workflow_emails_sent_in_period, workflow_billable_invocations_in_period, logs_and_traces_mb_in_period, logs_mb_in_period, apm_tracing_mb_in_period, logs_retention_30d_mb_in_period, logs_retention_mb_days_in_period, replay_vision_credits_used_in_period, mcp_event_count_in_period, data_pipelines, group_analytics. E.g. ["event_count_in_period","recording_count_in_period"]. Omit for all types.
     * @nullable
     */
    usage_types?: string | null
}

export type BillingProjectSpendTimeseriesRetrieveParams = {
    /**
     * JSON-encoded array of breakdown dimensions. Omit it for one series across the project. Pass `["type"]` for a series per product.
     * @nullable
     */
    breakdowns?: string | null
    /**
     * End date (YYYY-MM-DD, UTC), inclusive. Defaults to yesterday if both dates are omitted, or today if only start_date is provided.
     * @nullable
     */
    end_date?: string | null
    /**
     * @nullable
     */
    interval?: string | null
    /**
     * Start date (YYYY-MM-DD, UTC), or "all" for 2020-01-01. If both dates are omitted, defaults to 30 days ago.
     * @nullable
     */
    start_date?: string | null
    /**
     * JSON-encoded array of usage type identifiers to filter on. Valid values: event_count_in_period, exceptions_captured_in_period, recording_count_in_period, rows_synced_in_period, free_historical_rows_synced_in_period, survey_responses_count_in_period, mobile_recording_count_in_period, mobile_billable_recording_count_in_period, billable_feature_flag_requests_count_in_period, enhanced_persons_event_count_in_period, ai_event_count_in_period, cdp_billable_invocations_in_period, rows_exported_in_period, ai_credits_used_in_period, signals_credits_used_in_period, signals_spend_credits_used_in_period, posthog_code_credits_used_in_period, posthog_code_token_credits_used_in_period, sandbox_compute_credits_used_in_period, sandbox_compute_cpu_millicore_seconds_in_period, sandbox_compute_memory_mib_seconds_in_period, workflow_emails_sent_in_period, workflow_billable_invocations_in_period, logs_and_traces_mb_in_period, logs_mb_in_period, apm_tracing_mb_in_period, logs_retention_30d_mb_in_period, logs_retention_mb_days_in_period, replay_vision_credits_used_in_period, mcp_event_count_in_period, data_pipelines, group_analytics. E.g. ["event_count_in_period","recording_count_in_period"]. Omit for all types.
     * @nullable
     */
    usage_types?: string | null
}

export type BillingProjectUsageExportDownloadParams = {
    /**
     * JSON-encoded array of breakdown dimensions. Omit it for one series across the project. Pass `["type"]` for a series per product.
     * @nullable
     */
    breakdowns?: string | null
    /**
     * End date (YYYY-MM-DD, UTC), inclusive. Defaults to yesterday if both dates are omitted, or today if only start_date is provided.
     * @nullable
     */
    end_date?: string | null
    /**
     * @nullable
     */
    interval?: string | null
    /**
     * Start date (YYYY-MM-DD, UTC), or "all" for 2020-01-01. If both dates are omitted, defaults to 30 days ago.
     * @nullable
     */
    start_date?: string | null
    /**
     * JSON-encoded array of usage type identifiers to filter on. Valid values: event_count_in_period, exceptions_captured_in_period, recording_count_in_period, rows_synced_in_period, free_historical_rows_synced_in_period, survey_responses_count_in_period, mobile_recording_count_in_period, mobile_billable_recording_count_in_period, billable_feature_flag_requests_count_in_period, enhanced_persons_event_count_in_period, ai_event_count_in_period, cdp_billable_invocations_in_period, rows_exported_in_period, ai_credits_used_in_period, signals_credits_used_in_period, signals_spend_credits_used_in_period, posthog_code_credits_used_in_period, posthog_code_token_credits_used_in_period, sandbox_compute_credits_used_in_period, sandbox_compute_cpu_millicore_seconds_in_period, sandbox_compute_memory_mib_seconds_in_period, workflow_emails_sent_in_period, workflow_billable_invocations_in_period, logs_and_traces_mb_in_period, logs_mb_in_period, apm_tracing_mb_in_period, logs_retention_30d_mb_in_period, logs_retention_mb_days_in_period, replay_vision_credits_used_in_period, mcp_event_count_in_period, data_pipelines, group_analytics. E.g. ["event_count_in_period","recording_count_in_period"]. Omit for all types.
     * @nullable
     */
    usage_types?: string | null
}

export type BillingProjectUsageTimeseriesRetrieveParams = {
    /**
     * JSON-encoded array of breakdown dimensions. Omit it for one series across the project. Pass `["type"]` for a series per product.
     * @nullable
     */
    breakdowns?: string | null
    /**
     * End date (YYYY-MM-DD, UTC), inclusive. Defaults to yesterday if both dates are omitted, or today if only start_date is provided.
     * @nullable
     */
    end_date?: string | null
    /**
     * @nullable
     */
    interval?: string | null
    /**
     * Start date (YYYY-MM-DD, UTC), or "all" for 2020-01-01. If both dates are omitted, defaults to 30 days ago.
     * @nullable
     */
    start_date?: string | null
    /**
     * JSON-encoded array of usage type identifiers to filter on. Valid values: event_count_in_period, exceptions_captured_in_period, recording_count_in_period, rows_synced_in_period, free_historical_rows_synced_in_period, survey_responses_count_in_period, mobile_recording_count_in_period, mobile_billable_recording_count_in_period, billable_feature_flag_requests_count_in_period, enhanced_persons_event_count_in_period, ai_event_count_in_period, cdp_billable_invocations_in_period, rows_exported_in_period, ai_credits_used_in_period, signals_credits_used_in_period, signals_spend_credits_used_in_period, posthog_code_credits_used_in_period, posthog_code_token_credits_used_in_period, sandbox_compute_credits_used_in_period, sandbox_compute_cpu_millicore_seconds_in_period, sandbox_compute_memory_mib_seconds_in_period, workflow_emails_sent_in_period, workflow_billable_invocations_in_period, logs_and_traces_mb_in_period, logs_mb_in_period, apm_tracing_mb_in_period, logs_retention_30d_mb_in_period, logs_retention_mb_days_in_period, replay_vision_credits_used_in_period, mcp_event_count_in_period, data_pipelines, group_analytics. E.g. ["event_count_in_period","recording_count_in_period"]. Omit for all types.
     * @nullable
     */
    usage_types?: string | null
}
