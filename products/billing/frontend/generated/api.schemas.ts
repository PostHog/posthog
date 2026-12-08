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

/**
 * Credit balance uses the legacy source.
 *
 * * `legacy` - Legacy
 */
export type LegacyCreditBalanceApiMode = (typeof LegacyCreditBalanceApiMode)[keyof typeof LegacyCreditBalanceApiMode]

export const LegacyCreditBalanceApiMode = {
    Legacy: 'legacy',
} as const

export interface LegacyCreditBalanceApi {
    /** Credit balance uses the legacy source.
     *
     * * `legacy` - Legacy */
    mode: LegacyCreditBalanceApiMode
    /** Existing credit balance in USD, as a decimal string. */
    available: string
    /**
     * Existing customer-level credit expiry.
     * @nullable
     */
    expires_at: string | null
}

/**
 * Credit balance uses the live ledger.
 *
 * * `ledger` - Ledger
 */
export type LedgerCreditBalanceApiMode = (typeof LedgerCreditBalanceApiMode)[keyof typeof LedgerCreditBalanceApiMode]

export const LedgerCreditBalanceApiMode = {
    Ledger: 'ledger',
} as const

/**
 * * `utc_day` - Utc Day
 * * `startup_period` - Startup Period
 */
export type CreditPoolSerializerExpiryRuleEnumApi =
    (typeof CreditPoolSerializerExpiryRuleEnumApi)[keyof typeof CreditPoolSerializerExpiryRuleEnumApi]

export const CreditPoolSerializerExpiryRuleEnumApi = {
    UtcDay: 'utc_day',
    StartupPeriod: 'startup_period',
} as const

/**
 * * `include` - Include
 * * `exclude` - Exclude
 */
export type CreditRestrictionSerializerKindEnumApi =
    (typeof CreditRestrictionSerializerKindEnumApi)[keyof typeof CreditRestrictionSerializerKindEnumApi]

export const CreditRestrictionSerializerKindEnumApi = {
    Include: 'include',
    Exclude: 'exclude',
} as const

export interface CreditProductApi {
    /** Billing product key. */
    key: string
    /** Public product name. */
    name: string
}

export interface CreditRestrictionApi {
    /** Whether the named products are included or excluded.
     *
     * * `include` - Include
     * * `exclude` - Exclude */
    kind: CreditRestrictionSerializerKindEnumApi
    /** Exact included or excluded products. */
    products: CreditProductApi[]
}

export interface CreditPoolApi {
    /** Opaque credit pool identifier. */
    id: string
    /** Public credit category. */
    category: string
    /** Available USD, as a decimal string. */
    available: string
    /** USD being applied to invoices, as a decimal string. */
    pending: string
    /**
     * Nominal expiry day in UTC.
     * @nullable
     */
    expires_on: string | null
    /** How the expiry day applies to this pool.
     *
     * * `utc_day` - Utc Day
     * * `startup_period` - Startup Period */
    expiry_rule: CreditPoolSerializerExpiryRuleEnumApi
    /** Short display label for the exact product restrictions. */
    eligibility_label: string
    /** Null means all products. */
    restriction: CreditRestrictionApi | null
}

export interface LedgerCreditBalanceApi {
    /** Credit balance uses the live ledger.
     *
     * * `ledger` - Ledger */
    mode: LedgerCreditBalanceApiMode
    /** Currently available USD, as a decimal string. */
    available: string
    /** USD being applied to invoices, as a decimal string. */
    pending: string
    /** Pools with available credit or pending invoice applications. */
    pools: CreditPoolApi[]
}

export type BillingCreditBalanceApi = LegacyCreditBalanceApi | LedgerCreditBalanceApi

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
 * * `USD` - USD
 */
export type CurrencyEnumApi = (typeof CurrencyEnumApi)[keyof typeof CurrencyEnumApi]

export const CurrencyEnumApi = {
    Usd: 'USD',
} as const

/**
 * * `relative_increase` - Relative increase
 * * `absolute_value` - Absolute value
 * * `absolute_increase` - Absolute increase
 */
export type BillingAlertConfigurationThresholdTypeEnumApi =
    (typeof BillingAlertConfigurationThresholdTypeEnumApi)[keyof typeof BillingAlertConfigurationThresholdTypeEnumApi]

export const BillingAlertConfigurationThresholdTypeEnumApi = {
    RelativeIncrease: 'relative_increase',
    AbsoluteValue: 'absolute_value',
    AbsoluteIncrease: 'absolute_increase',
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
 * * `slack` - slack
 * * `webhook` - webhook
 * * `teams` - teams
 */
export type NotificationDestinationTypeEnumApi =
    (typeof NotificationDestinationTypeEnumApi)[keyof typeof NotificationDestinationTypeEnumApi]

export const NotificationDestinationTypeEnumApi = {
    Slack: 'slack',
    Webhook: 'webhook',
    Teams: 'teams',
} as const

export interface BillingAlertDestinationSummaryApi {
    type: NotificationDestinationTypeEnumApi
    hog_function_ids: string[]
}

export interface BillingAlertDestinationCreateDataApi {
    /** Destination type.
     *
     * * `slack` - slack
     * * `webhook` - webhook
     * * `teams` - teams */
    type: NotificationDestinationTypeEnumApi
    /** Slack integration ID in the alert execution project. */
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
     * @items.minItems 1
     * @items.maxItems 100
     */
    delete?: string[][]
    create?: BillingAlertDestinationCreateDataApi[]
}

export interface BillingAlertConfigurationApi {
    /** Unique identifier for this billing alert. */
    readonly id: string
    /** Organization this billing alert belongs to. */
    readonly organization_id: string
    /**
     * Team used as the execution context for internal notification destinations.
     * @nullable
     */
    readonly execution_team_id: number | null
    /**
     * User ID that created this alert.
     * @nullable
     */
    readonly created_by_id: number | null
    /**
     * User ID that last updated this alert.
     * @nullable
     */
    readonly updated_by_id: number | null
    /**
     * Display name for this billing alert.
     * @maxLength 160
     */
    name: string
    /** Optional internal description. */
    description?: string
    /** Whether scheduled checks should evaluate this alert. */
    enabled?: boolean
    /** Billing-period total to evaluate: current spend so far, or projected period-end spend.
     *
     * * `spend` - Spend
     * * `projected_spend` - Projected spend */
    metric?: BillingAlertConfigurationMetricEnumApi
    /** Server-controlled currency for spend values.
     *
     * * `USD` - USD */
    readonly currency: CurrencyEnumApi
    /** Revision incremented whenever evaluation behavior changes. */
    readonly configuration_revision: number
    /** Threshold rule type. The first version supports absolute value only.
     *
     * * `relative_increase` - Relative increase
     * * `absolute_value` - Absolute value
     * * `absolute_increase` - Absolute increase */
    threshold_type?: BillingAlertConfigurationThresholdTypeEnumApi
    /**
     * Reserved for future increase-over-baseline rules. Not used by absolute value alerts.
     * @nullable
     * @pattern ^-?\d{0,6}(?:\.\d{0,2})?$
     */
    threshold_percentage?: string | null
    /**
     * Absolute value or absolute increase that triggers absolute threshold alerts.
     * @nullable
     * @pattern ^-?\d{0,14}(?:\.\d{0,6})?$
     */
    threshold_value?: string | null
    /**
     * Reserved for future increase-over-baseline rules. Not used by absolute value alerts.
     * @minimum 1
     * @maximum 90
     */
    baseline_window_days?: number
    /** Current lifecycle state of this alert.
     *
     * * `not_firing` - Not firing
     * * `firing` - Firing
     * * `errored` - Errored
     * * `snoozed` - Snoozed
     * * `broken` - Broken */
    readonly state: BillingAlertConfigurationStateEnumApi
    /**
     * ISO 8601 timestamp until which evaluation and notifications are snoozed, or null to resume.
     * @nullable
     */
    snoozed_until?: string | null
    /**
     * When the next scheduled evaluation is due.
     * @nullable
     */
    readonly next_check_at: string | null
    /**
     * When this alert was last evaluated.
     * @nullable
     */
    readonly last_checked_at: string | null
    /**
     * When notifications were last delivered for this alert.
     * @nullable
     */
    readonly last_notified_at: string | null
    /** Number of consecutive failed evaluations. */
    readonly consecutive_failures: number
    /** Notification destination groups configured for this alert, including their shared HogFunctions. */
    readonly destinations: readonly BillingAlertDestinationSummaryApi[]
    /** Destination groups to create or delete in the same transaction as this configuration write. */
    destination_changes?: BillingAlertDestinationChangesApi
    /** When this alert was created. */
    readonly created_at: string
    /**
     * When this alert was last updated.
     * @nullable
     */
    readonly updated_at: string | null
}

export interface PaginatedBillingAlertConfigurationListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: BillingAlertConfigurationApi[]
}

export interface PatchedBillingAlertConfigurationApi {
    /** Unique identifier for this billing alert. */
    readonly id?: string
    /** Organization this billing alert belongs to. */
    readonly organization_id?: string
    /**
     * Team used as the execution context for internal notification destinations.
     * @nullable
     */
    readonly execution_team_id?: number | null
    /**
     * User ID that created this alert.
     * @nullable
     */
    readonly created_by_id?: number | null
    /**
     * User ID that last updated this alert.
     * @nullable
     */
    readonly updated_by_id?: number | null
    /**
     * Display name for this billing alert.
     * @maxLength 160
     */
    name?: string
    /** Optional internal description. */
    description?: string
    /** Whether scheduled checks should evaluate this alert. */
    enabled?: boolean
    /** Billing-period total to evaluate: current spend so far, or projected period-end spend.
     *
     * * `spend` - Spend
     * * `projected_spend` - Projected spend */
    metric?: BillingAlertConfigurationMetricEnumApi
    /** Server-controlled currency for spend values.
     *
     * * `USD` - USD */
    readonly currency?: CurrencyEnumApi
    /** Revision incremented whenever evaluation behavior changes. */
    readonly configuration_revision?: number
    /** Threshold rule type. The first version supports absolute value only.
     *
     * * `relative_increase` - Relative increase
     * * `absolute_value` - Absolute value
     * * `absolute_increase` - Absolute increase */
    threshold_type?: BillingAlertConfigurationThresholdTypeEnumApi
    /**
     * Reserved for future increase-over-baseline rules. Not used by absolute value alerts.
     * @nullable
     * @pattern ^-?\d{0,6}(?:\.\d{0,2})?$
     */
    threshold_percentage?: string | null
    /**
     * Absolute value or absolute increase that triggers absolute threshold alerts.
     * @nullable
     * @pattern ^-?\d{0,14}(?:\.\d{0,6})?$
     */
    threshold_value?: string | null
    /**
     * Reserved for future increase-over-baseline rules. Not used by absolute value alerts.
     * @minimum 1
     * @maximum 90
     */
    baseline_window_days?: number
    /** Current lifecycle state of this alert.
     *
     * * `not_firing` - Not firing
     * * `firing` - Firing
     * * `errored` - Errored
     * * `snoozed` - Snoozed
     * * `broken` - Broken */
    readonly state?: BillingAlertConfigurationStateEnumApi
    /**
     * ISO 8601 timestamp until which evaluation and notifications are snoozed, or null to resume.
     * @nullable
     */
    snoozed_until?: string | null
    /**
     * When the next scheduled evaluation is due.
     * @nullable
     */
    readonly next_check_at?: string | null
    /**
     * When this alert was last evaluated.
     * @nullable
     */
    readonly last_checked_at?: string | null
    /**
     * When notifications were last delivered for this alert.
     * @nullable
     */
    readonly last_notified_at?: string | null
    /** Number of consecutive failed evaluations. */
    readonly consecutive_failures?: number
    /** Notification destination groups configured for this alert, including their shared HogFunctions. */
    readonly destinations?: readonly BillingAlertDestinationSummaryApi[]
    /** Destination groups to create or delete in the same transaction as this configuration write. */
    destination_changes?: BillingAlertDestinationChangesApi
    /** When this alert was created. */
    readonly created_at?: string
    /**
     * When this alert was last updated.
     * @nullable
     */
    readonly updated_at?: string | null
}

/**
 * * `check` - Check
 * * `firing` - Firing
 * * `resolved` - Resolved
 * * `errored` - Errored
 * * `broken_config` - Broken config
 */
export type BillingAlertEventKindEnumApi =
    (typeof BillingAlertEventKindEnumApi)[keyof typeof BillingAlertEventKindEnumApi]

export const BillingAlertEventKindEnumApi = {
    Check: 'check',
    Firing: 'firing',
    Resolved: 'resolved',
    Errored: 'errored',
    BrokenConfig: 'broken_config',
} as const

/**
 * * `scheduled` - Scheduled
 * * `manual` - Manual
 */
export type BillingAlertEventSourceEnumApi =
    (typeof BillingAlertEventSourceEnumApi)[keyof typeof BillingAlertEventSourceEnumApi]

export const BillingAlertEventSourceEnumApi = {
    Scheduled: 'scheduled',
    Manual: 'manual',
} as const

export interface BillingAlertEventApi {
    /** Unique identifier for this billing alert event. */
    readonly id: string
    /** Event kind for a check, state transition, or delivery-worthy alert event.
     *
     * * `check` - Check
     * * `firing` - Firing
     * * `resolved` - Resolved
     * * `errored` - Errored
     * * `broken_config` - Broken config */
    readonly kind: BillingAlertEventKindEnumApi
    /** Whether this evaluation was scheduled or manually requested.
     *
     * * `scheduled` - Scheduled
     * * `manual` - Manual */
    readonly source: BillingAlertEventSourceEnumApi
    /** Attempt number for this billing date and configuration revision. */
    readonly attempt_number: number
    /** When this event was recorded. */
    readonly created_at: string
    /**
     * Billing data date evaluated by this event.
     * @nullable
     */
    readonly evaluation_date: string | null
    /** Configuration revision used for this evaluation. */
    readonly configuration_revision: number
    /**
     * Start of the evaluated billing period.
     * @nullable
     */
    readonly period_start: string | null
    /**
     * End of the evaluated billing period.
     * @nullable
     */
    readonly period_end: string | null
    /** Billing metric evaluated by this event.
     *
     * * `spend` - Spend
     * * `projected_spend` - Projected spend */
    readonly metric: BillingAlertConfigurationMetricEnumApi
    /**
     * Metric value for the evaluated billing date.
     * @nullable
     * @pattern ^-?\d{0,14}(?:\.\d{0,6})?$
     */
    readonly current_value: string | null
    /**
     * Average metric value across the baseline window.
     * @nullable
     * @pattern ^-?\d{0,14}(?:\.\d{0,6})?$
     */
    readonly baseline_value: string | null
    /**
     * Current value minus the baseline value.
     * @nullable
     * @pattern ^-?\d{0,14}(?:\.\d{0,6})?$
     */
    readonly absolute_delta: string | null
    /**
     * Percentage change against the baseline value.
     * @nullable
     * @pattern ^-?\d{0,22}(?:\.\d{0,6})?$
     */
    readonly relative_delta_percentage: string | null
    /** Whether the evaluated value breached the configured threshold. */
    readonly threshold_breached: boolean
    /** Alert state before this event was applied.
     *
     * * `not_firing` - Not firing
     * * `firing` - Firing
     * * `errored` - Errored
     * * `snoozed` - Snoozed
     * * `broken` - Broken */
    readonly state_before: BillingAlertConfigurationStateEnumApi | null
    /** Alert state after this event was applied.
     *
     * * `not_firing` - Not firing
     * * `firing` - Firing
     * * `errored` - Errored
     * * `snoozed` - Snoozed
     * * `broken` - Broken */
    readonly state_after: BillingAlertConfigurationStateEnumApi | null
    /**
     * When notifications for this event were delivered.
     * @nullable
     */
    readonly notification_sent_at: string | null
    /** Notification targets recorded for this event. */
    readonly targets_notified: unknown
    /**
     * Milliseconds spent fetching billing data for this evaluation.
     * @nullable
     */
    readonly query_duration_ms: number | null
    /**
     * Exception class name recorded when the evaluation failed.
     * @nullable
     */
    readonly error_code: string | null
    /**
     * Failure description recorded when the evaluation failed.
     * @nullable
     */
    readonly error_message: string | null
    /** Human-readable explanation of the evaluation outcome. */
    readonly reason: string
}

export interface BillingAlertCheckNowResponseApi {
    /** Evaluation event recorded by the manual check, or null for a paused preview. */
    event?: BillingAlertEventApi | null
    /** Number of destination HogFunctions queued. */
    dispatched_destinations: number
    /** True when the alert is paused: it was evaluated but no notifications were sent. */
    preview: boolean
    /** Whether the evaluated billing-period total breached the configured threshold. */
    threshold_breached: boolean
    /**
     * Evaluated billing-period total, or null when billing data was not available.
     * @nullable
     */
    current_value?: string | null
}

export interface BillingAlertDestinationResponseApi {
    hog_function_ids: string[]
}

export interface BillingAlertDeleteDestinationApi {
    /**
     * HogFunction IDs to delete as one atomic destination group.
     * @minItems 1
     * @maxItems 100
     */
    hog_function_ids: string[]
}

export interface PaginatedBillingAlertEventListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: BillingAlertEventApi[]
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

/**
 * * `product_analytics` - Product analytics
 * * `session_replay` - Session replay
 * * `feature_flags` - Feature flags
 */
export type SelfBuildCostProductEnumApi = (typeof SelfBuildCostProductEnumApi)[keyof typeof SelfBuildCostProductEnumApi]

export const SelfBuildCostProductEnumApi = {
    ProductAnalytics: 'product_analytics',
    SessionReplay: 'session_replay',
    FeatureFlags: 'feature_flags',
} as const

/**
 * * `build` - Build their own
 * * `self_host` - Self-host PostHog
 */
export type SelfBuildCostOptionEnumApi = (typeof SelfBuildCostOptionEnumApi)[keyof typeof SelfBuildCostOptionEnumApi]

export const SelfBuildCostOptionEnumApi = {
    Build: 'build',
    SelfHost: 'self_host',
} as const

/**
 * * `united_states` - United States
 * * `canada_uk_australia` - Canada, UK, Australia
 * * `western_northern_europe` - Western and Northern Europe
 * * `eastern_europe_latin_america` - Eastern Europe, Latin America
 * * `india_southeast_asia` - India, Southeast Asia
 */
export type SelfBuildCostEngineerLocationEnumApi =
    (typeof SelfBuildCostEngineerLocationEnumApi)[keyof typeof SelfBuildCostEngineerLocationEnumApi]

export const SelfBuildCostEngineerLocationEnumApi = {
    UnitedStates: 'united_states',
    CanadaUkAustralia: 'canada_uk_australia',
    WesternNorthernEurope: 'western_northern_europe',
    EasternEuropeLatinAmerica: 'eastern_europe_latin_america',
    IndiaSoutheastAsia: 'india_southeast_asia',
} as const

/**
 * * `two_step` - Two-step search
 * * `native` - Native search
 */
export type SelfBuildCostReplaySearchEnumApi =
    (typeof SelfBuildCostReplaySearchEnumApi)[keyof typeof SelfBuildCostReplaySearchEnumApi]

export const SelfBuildCostReplaySearchEnumApi = {
    TwoStep: 'two_step',
    Native: 'native',
} as const

/**
 * * `toggles` - Toggles, rollouts and targeting on sent properties
 * * `stored_properties` - Stored person and group properties and static cohorts
 * * `flag_call_events` - Flag call events for analysis
 */
export type SelfBuildCostFlagNeedEnumApi =
    (typeof SelfBuildCostFlagNeedEnumApi)[keyof typeof SelfBuildCostFlagNeedEnumApi]

export const SelfBuildCostFlagNeedEnumApi = {
    Toggles: 'toggles',
    StoredProperties: 'stored_properties',
    FlagCallEvents: 'flag_call_events',
} as const

/**
 * Every field is optional. A missing field comes from the organization's billing, or else from the
 * defaults in PostHog's build-vs-buy guide, and the response labels which.
 */
export interface SelfBuildCostRequestApi {
    /**
     * The PostHog products the build or self-host would replace. Omit to use every product with spend on the organization's current bill. Pass it when the user asks about fewer products.
     * @maxItems 3
     */
    products_replaced?: SelfBuildCostProductEnumApi[]
    /** build: replace PostHog with their own system. self_host: run PostHog on their own infrastructure. Defaults to build. Use self_host only when the user asks about self-hosting.
     *
     * * `build` - Build their own
     * * `self_host` - Self-host PostHog */
    option?: SelfBuildCostOptionEnumApi
    /**
     * Events a month. Omit to use this billing period's projected events from the organization's bill.
     * @minimum 0
     * @maximum 2147483647
     */
    events_per_month?: number
    /**
     * Web and mobile recordings a month. Omit to use the projected recordings from the bill.
     * @minimum 0
     * @maximum 2147483647
     */
    recordings_per_month?: number
    /**
     * Feature flag requests a month. Omit to use the projected requests from the bill.
     * @minimum 0
     * @maximum 2147483647
     */
    feature_flag_requests_per_month?: number
    /**
     * Months of data the team needs to keep. Recorded with the estimate but not priced: pass storage_monthly_usd to price storage.
     * @minimum 1
     * @maximum 120
     */
    retention_months?: number
    /**
     * What one engineer costs the company a year, all in (salary, taxes, benefits, equipment), in USD. Omit to use the default for engineer_location.
     * @minimum 1
     * @maximum 10000000
     */
    engineer_cost_per_year_usd?: number
    /** Where the engineers are based, or would be hired. Picks the engineer cost default.
     *
     * * `united_states` - United States
     * * `canada_uk_australia` - Canada, UK, Australia
     * * `western_northern_europe` - Western and Northern Europe
     * * `eastern_europe_latin_america` - Eastern Europe, Latin America
     * * `india_southeast_asia` - India, Southeast Asia */
    engineer_location?: SelfBuildCostEngineerLocationEnumApi
    /**
     * ISO 3166-1 alpha-2 code of the country where the engineers are based or would be hired, for example DE. Picks engineer_location when the country sits in one row of the guide's table. A country in no row is treated as unknown, and the response says so: then pass engineer_location with the closest match. Ignored when engineer_location or engineer_cost_per_year_usd is given.
     * @pattern ^[A-Za-z]{2}$
     */
    engineer_country?: string
    /**
     * Engineer-months to build or set up the alternative. Omit to use the guide's default. Pass 0 to check the result when the user expects a very fast build.
     * @minimum 0
     * @maximum 10000
     */
    build_engineer_months?: number
    /**
     * The team's own estimate of ongoing headcount, in full-time engineers, including on-call. Omit to use the guide's staffing default for the volume.
     * @minimum 0
     * @maximum 1000
     */
    maintenance_fte?: number
    /**
     * Monthly infrastructure cost of the alternative, in USD. Omit to use the guide's default, which exists only for events.
     * @minimum 0
     * @maximum 1000000000
     */
    infra_monthly_usd?: number
    /**
     * Monthly storage cost in USD, on top of infra_monthly_usd. The infrastructure default already includes storage, so pass this only with the team's own figure.
     * @minimum 0
     * @maximum 1000000000
     */
    storage_monthly_usd?: number
    /** Session replay only. two_step: another analytics tool finds sessions. native: filtering inside the replay tool. Defaults to two_step.
     *
     * * `two_step` - Two-step search
     * * `native` - Native search */
    replay_search?: SelfBuildCostReplaySearchEnumApi
    /**
     * Session replay only. Mobile platforms (iOS, Android) a replay build must record. Defaults to 0.
     * @minimum 0
     * @maximum 2
     */
    mobile_platforms?: number
    /**
     * Feature flags only. What the flag build must do. toggles is always included. Defaults to toggles only.
     * @maxItems 3
     */
    flag_needs?: SelfBuildCostFlagNeedEnumApi[]
    /**
     * Share of events and recordings the user would keep with sampling, between 0.01 and 1. Used to price the sampling reduction on the organization's own tiers.
     * @minimum 0.01
     * @maximum 1
     */
    sampling_rate?: number
    /**
     * Share of events the user could stop sending because nobody uses them. Used to price that reduction on the organization's own tiers.
     * @minimum 0
     * @maximum 0.99
     */
    drop_events_share?: number
    /**
     * Share of events the build would take over, between 0.01 and 1, when the user keeps the rest on PostHog. Defaults to 1. The build is sized for that share, and the events left on PostHog are priced on the organization's tiers.
     * @minimum 0.01
     * @maximum 1
     */
    events_share_replaced?: number
    /** Whether the build needs person processing: identified users, person properties, and joining anonymous activity to logged-in users. Ask the user. Omit to use the share of identified events on the bill. True prices identified events at twice the compute by default and keeps them on the PostHog side. False leaves persons out of both sides. */
    person_processing?: boolean
    /**
     * The team's estimate of extra ongoing headcount for person processing. Has no default, so the estimate leaves it out when omitted. Ask the team.
     * @minimum 0
     * @maximum 100
     */
    person_processing_extra_fte?: number
    /**
     * The team's estimate of extra engineer-months to build person processing. Has no default. Ask the team.
     * @minimum 0
     * @maximum 600
     */
    person_processing_extra_build_months?: number
    /**
     * How many times the compute of an anonymous event an event with person processing needs. Defaults to 2, a planning figure. Pass the team's own figure when they have one.
     * @minimum 1
     * @maximum 10
     */
    person_processing_compute_factor?: number
}

export interface SelfBuildCostBySalaryApi {
    /** The figure at the lowest engineer cost in self_build.engineer_cost_per_year_usd. */
    min_location_salary: number
    /** The figure at the highest engineer cost in self_build.engineer_cost_per_year_usd. Equal to min_location_salary when the engineer cost is one figure. */
    max_location_salary: number
}

/**
 * Every row of the guide's engineer cost table, as yearly all-in cost per engineer. Use it to show the user how the result moves with location.
 */
export type SelfBuildCostApiEngineerCostByLocation = { [key: string]: SelfBuildCostBySalaryApi }

/**
 * What each field in this response means, keyed by field name.
 */
export type SelfBuildCostApiDefinitions = { [key: string]: string }

/**
 * * `agent_cost` - Agent cost
 * * `agent_location` - Agent location
 * * `country` - Country
 * * `unknown_location` - Unknown location
 */
export type SelfBuildCostEngineerCostBasisEnumApi =
    (typeof SelfBuildCostEngineerCostBasisEnumApi)[keyof typeof SelfBuildCostEngineerCostBasisEnumApi]

export const SelfBuildCostEngineerCostBasisEnumApi = {
    AgentCost: 'agent_cost',
    AgentLocation: 'agent_location',
    Country: 'country',
    UnknownLocation: 'unknown_location',
} as const

/**
 * * `one_time` - One-time
 * * `year` - Per year
 */
export type SelfBuildCostPerEnumApi = (typeof SelfBuildCostPerEnumApi)[keyof typeof SelfBuildCostPerEnumApi]

export const SelfBuildCostPerEnumApi = {
    OneTime: 'one_time',
    Year: 'year',
} as const

export interface SelfBuildCostLineItemApi {
    key: string
    label: string
    /** Whether cost_usd is paid once or each year.
     *
     * * `one_time` - One-time
     * * `year` - Per year */
    per: SelfBuildCostPerEnumApi
    cost_usd: SelfBuildCostBySalaryApi
    /** How the line is worked out. */
    basis: string
}

export interface SelfBuildCostBuildApi {
    /** The row of the guide's engineer cost table the costs use. Null when the agent passed engineer_cost_per_year_usd.
     *
     * * `united_states` - United States
     * * `canada_uk_australia` - Canada, UK, Australia
     * * `western_northern_europe` - Western and Northern Europe
     * * `eastern_europe_latin_america` - Eastern Europe, Latin America
     * * `india_southeast_asia` - India, Southeast Asia */
    engineer_location: SelfBuildCostEngineerLocationEnumApi | null
    /** Where the engineer cost came from. agent_cost: the agent passed a cost. agent_location: the agent passed engineer_location. country: the agent passed engineer_country and it maps to a row. unknown_location: the location is unknown, so the US row is used. Tell the user, and offer to rerun with their location.
     *
     * * `agent_cost` - Agent cost
     * * `agent_location` - Agent location
     * * `country` - Country
     * * `unknown_location` - Unknown location */
    engineer_cost_basis: SelfBuildCostEngineerCostBasisEnumApi
    engineer_cost_per_year_usd: SelfBuildCostBySalaryApi
    /** Engineer-months to build or set up the alternative: the team's figure, or the middle of the guide's range. */
    build_engineer_months: number
    /** Ongoing full-time engineers, including on-call, that the self-build cost uses: the team's figure, or typical_headcount_for_volume, plus person_processing_extra_fte when given. */
    maintenance_fte: number
    one_time_usd: SelfBuildCostBySalaryApi
    yearly_usd: SelfBuildCostBySalaryApi
    total_over_horizon_usd: SelfBuildCostBySalaryApi
    line_items: SelfBuildCostLineItemApi[]
}

/**
 * Monthly cost per bill line.
 */
export type SelfBuildCostPostHogApiLines = { [key: string]: number }

export interface SelfBuildCostPostHogApi {
    /** After the organization's discount. */
    monthly_usd: number
    monthly_usd_before_discount: number
    yearly_usd: number
    total_over_horizon_usd: number
    /** Monthly cost per bill line. */
    lines: SelfBuildCostPostHogApiLines
    /** What stays on the PostHog bill when only part of the events move, from events_share_replaced. 0 when every event moves. */
    kept_on_posthog_monthly_usd: number
}

/**
 * * `estimated` - Estimated
 * * `already_applied` - Already applied
 * * `needs_input` - Needs input
 * * `not_estimated` - Not estimated
 */
export type SelfBuildCostReductionStatusEnumApi =
    (typeof SelfBuildCostReductionStatusEnumApi)[keyof typeof SelfBuildCostReductionStatusEnumApi]

export const SelfBuildCostReductionStatusEnumApi = {
    Estimated: 'estimated',
    AlreadyApplied: 'already_applied',
    NeedsInput: 'needs_input',
    NotEstimated: 'not_estimated',
} as const

export interface SelfBuildCostReductionApi {
    key: string
    label: string
    status: SelfBuildCostReductionStatusEnumApi
    /** @nullable */
    monthly_saving_usd: number | null
    note: string
}

export interface SelfBuildCostHeadcountApi {
    /** The current PostHog bill minus the alternative's infrastructure and its one-off build cost spread over the horizon. This is what is left each month to pay the engineers who run it. Below 0, the bill does not cover those costs even before anyone runs it. */
    monthly_left_for_engineers_usd: SelfBuildCostBySalaryApi
    /** The same, against posthog_after_reductions. */
    monthly_left_for_engineers_after_reductions_usd: SelfBuildCostBySalaryApi
    /** How many full-time engineers monthly_left_for_engineers_usd pays for. The alternative saves money only if it runs on fewer. Never below 0. */
    headcount_to_beat_current_bill: SelfBuildCostBySalaryApi
    /** The same, against posthog_after_reductions. */
    headcount_to_beat_reduced_bill: SelfBuildCostBySalaryApi
    /** headcount_to_beat_current_bill with no one-off build cost, for a user who expects a very fast build. */
    headcount_to_beat_current_bill_if_build_is_free: SelfBuildCostBySalaryApi
    /** The middle of PostHog's build-vs-buy guide's estimate of the ongoing headcount, including on-call, to run the alternative at this volume. A planning judgement, not a benchmark. */
    typical_headcount_for_volume: number
    /** The guide's floor: at least two engineers who know each system, so one can be away. 0.2 for analytics or any self-host, 0.5 for a replay or flags build, added up across the products. */
    minimum_headcount_to_own_it: number
    /**
     * The team's own headcount estimate, when the agent passed maintenance_fte.
     * @nullable
     */
    team_headcount_estimate: number | null
}

/**
 * * `agent` - Passed in the call
 * * `organization` - Read from the organization's billing
 * * `default` - Build-vs-buy guide default
 */
export type SelfBuildCostInputSourceEnumApi =
    (typeof SelfBuildCostInputSourceEnumApi)[keyof typeof SelfBuildCostInputSourceEnumApi]

export const SelfBuildCostInputSourceEnumApi = {
    Agent: 'agent',
    Organization: 'organization',
    Default: 'default',
} as const

export interface SelfBuildCostInputApi {
    name: string
    value: unknown
    /** agent: passed in the call. organization: read from the organization's billing. default: the build-vs-buy guide's default.
     *
     * * `agent` - Passed in the call
     * * `organization` - Read from the organization's billing
     * * `default` - Build-vs-buy guide default */
    source: SelfBuildCostInputSourceEnumApi
    /** @nullable */
    note: string | null
}

export interface SelfBuildCostApi {
    model_version: string
    option: SelfBuildCostOptionEnumApi
    products_replaced: SelfBuildCostProductEnumApi[]
    horizon_months: number
    self_build: SelfBuildCostBuildApi
    posthog_current: SelfBuildCostPostHogApi
    posthog_after_reductions: SelfBuildCostPostHogApi
    reductions: SelfBuildCostReductionApi[]
    headcount: SelfBuildCostHeadcountApi
    /** Every row of the guide's engineer cost table, as yearly all-in cost per engineer. Use it to show the user how the result moves with location. */
    engineer_cost_by_location: SelfBuildCostApiEngineerCostByLocation
    inputs: SelfBuildCostInputApi[]
    caveats: string[]
    summary: string
    /** What each field in this response means, keyed by field name. */
    definitions: SelfBuildCostApiDefinitions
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

/**
 * * `legacy` - Legacy
 */
export type LegacyCreditBalanceSerializerModeEnumApi =
    (typeof LegacyCreditBalanceSerializerModeEnumApi)[keyof typeof LegacyCreditBalanceSerializerModeEnumApi]

export const LegacyCreditBalanceSerializerModeEnumApi = {
    Legacy: 'legacy',
} as const

/**
 * * `ledger` - Ledger
 */
export type LedgerCreditBalanceSerializerModeEnumApi =
    (typeof LedgerCreditBalanceSerializerModeEnumApi)[keyof typeof LedgerCreditBalanceSerializerModeEnumApi]

export const LedgerCreditBalanceSerializerModeEnumApi = {
    Ledger: 'ledger',
} as const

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
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type BillingAlertsEventsListParams = {
    /**
     * Number of results to return per page.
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
