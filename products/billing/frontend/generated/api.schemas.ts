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

export interface AICreditCardApi {
    /** The card brand, such as "visa". */
    brand: string
    /** The last four digits of the card number. */
    last4: string
    /** The month the card expires. */
    exp_month: number
    /** The year the card expires. */
    exp_year: number
}

export interface AICreditCardResponseApi {
    /** The card that pays for AI credits. Null when none. */
    card: AICreditCardApi | null
}

export interface AICreditCheckoutRequestApi {
    /** Organization selected when this payment flow started. */
    organization_id: string
    /**
     * The AI credit to buy, in USD, such as "50.00". At least $20.00 and at most $25,000.00.
     * @pattern ^-?\d{0,10}(?:\.\d{0,2})?$
     */
    amount_usd: string
}

/**
 * * `open` - Open
 * * `processing` - Processing
 * * `requires_action` - Requires action
 * * `paid` - Paid
 * * `canceled` - Canceled
 */
export type AICreditCheckoutStatusEnumApi =
    (typeof AICreditCheckoutStatusEnumApi)[keyof typeof AICreditCheckoutStatusEnumApi]

export const AICreditCheckoutStatusEnumApi = {
    Open: 'open',
    Processing: 'processing',
    RequiresAction: 'requires_action',
    Paid: 'paid',
    Canceled: 'canceled',
} as const

/**
 * * `added` - Added
 * * `pending` - Pending
 */
export type AICreditHistoryStatusEnumApi =
    (typeof AICreditHistoryStatusEnumApi)[keyof typeof AICreditHistoryStatusEnumApi]

export const AICreditHistoryStatusEnumApi = {
    Added: 'added',
    Pending: 'pending',
} as const

export interface AICreditCheckoutApi {
    /** Stripe's ID for the PaymentIntent of this checkout. Each later call on the checkout names it. */
    payment_intent_id: string
    /** Open until the person confirms the payment, also after a declined attempt, which can try again on the same checkout. Processing or requires_action while Stripe finishes a confirmed payment. Paid when the payment succeeded. Canceled when the checkout ended without a charge.
     *
     * * `open` - Open
     * * `processing` - Processing
     * * `requires_action` - Requires action
     * * `paid` - Paid
     * * `canceled` - Canceled */
    status: AICreditCheckoutStatusEnumApi
    /**
     * The AI credit to buy, in USD.
     * @pattern ^-?\d{0,10}(?:\.\d{0,2})?$
     */
    amount_usd: string
    /**
     * The tax on it, in USD.
     * @pattern ^-?\d{0,10}(?:\.\d{0,2})?$
     */
    tax_usd: string
    /**
     * What the card is charged, in USD.
     * @pattern ^-?\d{0,10}(?:\.\d{0,2})?$
     */
    total_usd: string
    /**
     * Confirm the PaymentIntent with Stripe.js with this secret. Present only while the checkout is open or requires action.
     * @nullable
     */
    client_secret?: string | null
    /**
     * Stripe's message for the last failed attempt, while the checkout is open after it. Null otherwise.
     * @nullable
     */
    decline_message?: string | null
    /** For a paid checkout, pending until billing adds the credit to the AI balance. Null otherwise.
     *
     * * `added` - Added
     * * `pending` - Pending */
    credit_status?: AICreditHistoryStatusEnumApi | null
}

export interface AIAutomaticReloadChangesApi {
    /** Turn automatic reload on or off. */
    enabled?: boolean
    /**
     * Reload when the AI balance drops below this many USD, such as "20.00". Pass null for no threshold.
     * @nullable
     * @pattern ^-?\d{0,10}(?:\.\d{0,2})?$
     */
    low_balance_threshold_usd?: string | null
    /**
     * The AI balance in USD that a reload brings the organization up to. At least $20.00 more than the low-balance amount, and at most $25,000.00.
     * @nullable
     * @pattern ^-?\d{0,10}(?:\.\d{0,2})?$
     */
    target_usd?: string | null
    /**
     * The most credit that automatic reloads buy in a billing period, in USD, before tax. At least $20.00. Pass null for no limit.
     * @nullable
     * @pattern ^-?\d{0,10}(?:\.\d{0,2})?$
     */
    monthly_reload_limit_usd?: string | null
    /**
     * The exact words the person agreed to. Turning automatic reload on needs them.
     * @maxLength 2000
     */
    consent_text?: string
}

export interface PatchedAICreditCheckoutUpdateRequestApi {
    /** Organization selected when this payment flow started. */
    organization_id?: string
    /**
     * The AI credit to buy, in USD, such as "50.00". At least $20.00 and at most $25,000.00.
     * @pattern ^-?\d{0,10}(?:\.\d{0,2})?$
     */
    amount_usd?: string
    /**
     * The total, tax included, that the page shows. Send it right before you confirm the payment. When billing works out another total, it changes the checkout and answers 409 with the new total. Leave it out while the person changes the amount.
     * @nullable
     * @pattern ^-?\d{0,10}(?:\.\d{0,2})?$
     */
    total_usd?: string | null
    /** The automatic reload that billing turns on when this payment succeeds, with the words the person agreed to. Send the person's current choice with each change. Null means no automatic reload with this payment. */
    automatic_reload?: AIAutomaticReloadChangesApi | null
}

export interface AICreditCheckoutConflictApi {
    /** ai_credits_total_changed when billing worked out another total, or ai_credits_checkout_closed when the checkout is no longer open. */
    code: string
    /** What happened, in words for the person. */
    detail: string
    /** The checkout as billing has it now. */
    checkout: AICreditCheckoutApi
}

/**
 * * `processing` - Processing
 * * `requires_action` - Requires action
 */
export type AICreditInProgressStatusEnumApi =
    (typeof AICreditInProgressStatusEnumApi)[keyof typeof AICreditInProgressStatusEnumApi]

export const AICreditInProgressStatusEnumApi = {
    Processing: 'processing',
    RequiresAction: 'requires_action',
} as const

export interface AICreditInProgressEntryApi {
    /** When the person paid for the purchase. */
    created_at: string
    /**
     * The AI credit to buy, in USD.
     * @pattern ^-?\d{0,10}(?:\.\d{0,2})?$
     */
    amount_usd: string
    /**
     * The tax on it, in USD.
     * @pattern ^-?\d{0,10}(?:\.\d{0,2})?$
     */
    tax_usd: string
    /**
     * The amount to charge to the card, in USD.
     * @pattern ^-?\d{0,10}(?:\.\d{0,2})?$
     */
    total_usd: string
    /** Processing or requires_action until Stripe has a final answer for the confirmed payment.
     *
     * * `processing` - Processing
     * * `requires_action` - Requires action */
    status: AICreditInProgressStatusEnumApi
    /** Stripe's ID for the PaymentIntent of the purchase. */
    payment_intent_id: string
}

/**
 * * `purchase` - Purchase
 * * `automatic_reload` - Automatic reload
 */
export type AICreditHistoryKindEnumApi = (typeof AICreditHistoryKindEnumApi)[keyof typeof AICreditHistoryKindEnumApi]

export const AICreditHistoryKindEnumApi = {
    Purchase: 'purchase',
    AutomaticReload: 'automatic_reload',
} as const

export interface AICreditHistoryEntryApi {
    /** When the purchase or reload was made. */
    created_at: string
    /** A purchase by a person, or an automatic reload.
     *
     * * `purchase` - Purchase
     * * `automatic_reload` - Automatic reload */
    kind: AICreditHistoryKindEnumApi
    /**
     * The AI credit bought, in USD.
     * @pattern ^-?\d{0,10}(?:\.\d{0,2})?$
     */
    amount_usd: string
    /**
     * The tax charged on it, in USD.
     * @pattern ^-?\d{0,10}(?:\.\d{0,2})?$
     */
    tax_usd: string
    /**
     * The amount charged to the card, in USD.
     * @pattern ^-?\d{0,10}(?:\.\d{0,2})?$
     */
    total_usd: string
    /** Pending until the top-up's invoice adds the credit.
     *
     * * `added` - Added
     * * `pending` - Pending */
    status: AICreditHistoryStatusEnumApi
    /**
     * Stripe's receipt for the payment.
     * @nullable
     */
    receipt_url: string | null
    /**
     * Stripe's ID for the payment, as the purchase answer names it.
     * @nullable
     */
    payment_id?: string | null
}

export interface AICreditHistoryResponseApi {
    /** Confirmed purchases that are not paid and not finished yet, newest first. */
    in_progress: AICreditInProgressEntryApi[]
    /** Purchases and automatic reloads, newest first. */
    results: AICreditHistoryEntryApi[]
    /** Whether older entries follow. */
    has_more: boolean
}

/**
 * * `card_declined` - Card declined
 * * `authentication_required` - Card needs authentication
 * * `no_card` - No card on file
 * * `no_address` - No billing address on the card
 */
export type AIReloadDisabledReasonEnumApi =
    (typeof AIReloadDisabledReasonEnumApi)[keyof typeof AIReloadDisabledReasonEnumApi]

export const AIReloadDisabledReasonEnumApi = {
    CardDeclined: 'card_declined',
    AuthenticationRequired: 'authentication_required',
    NoCard: 'no_card',
    NoAddress: 'no_address',
} as const

export interface AIAutomaticReloadSettingsApi {
    /** Whether automatic reload is on. */
    enabled: boolean
    /**
     * The AI balance in USD that a reload brings the organization up to.
     * @nullable
     * @pattern ^-?\d{0,10}(?:\.\d{0,2})?$
     */
    target_usd: string | null
    /**
     * The most credit that automatic reloads buy in a billing period, in USD, before tax. Null means no limit.
     * @nullable
     * @pattern ^-?\d{0,10}(?:\.\d{0,2})?$
     */
    monthly_reload_limit_usd: string | null
    /** Why billing turned automatic reload off after a failed reload. Null otherwise.
     *
     * * `card_declined` - Card declined
     * * `authentication_required` - Card needs authentication
     * * `no_card` - No card on file
     * * `no_address` - No billing address on the card */
    disabled_reason: AIReloadDisabledReasonEnumApi | null
    /**
     * When billing turned automatic reload off after a failed reload.
     * @nullable
     */
    disabled_at: string | null
}

export interface AICreditSettingsResponseApi {
    /**
     * Automatic reload charges the card when the AI balance drops below this many USD.
     * @nullable
     * @pattern ^-?\d{0,10}(?:\.\d{0,2})?$
     */
    low_balance_threshold_usd: string | null
    /** The automatic reload settings. */
    automatic_reload: AIAutomaticReloadSettingsApi
}

export interface PatchedAIAutomaticReloadRequestApi {
    /** Organization selected when this payment flow started. */
    organization_id?: string
    /** Turn automatic reload on or off. */
    enabled?: boolean
    /**
     * Reload when the AI balance drops below this many USD, such as "20.00". Pass null for no threshold.
     * @nullable
     * @pattern ^-?\d{0,10}(?:\.\d{0,2})?$
     */
    low_balance_threshold_usd?: string | null
    /**
     * The AI balance in USD that a reload brings the organization up to. At least $20.00 more than the low-balance amount, and at most $25,000.00.
     * @nullable
     * @pattern ^-?\d{0,10}(?:\.\d{0,2})?$
     */
    target_usd?: string | null
    /**
     * The most credit that automatic reloads buy in a billing period, in USD, before tax. At least $20.00. Pass null for no limit.
     * @nullable
     * @pattern ^-?\d{0,10}(?:\.\d{0,2})?$
     */
    monthly_reload_limit_usd?: string | null
    /**
     * The exact words the person agreed to. Turning automatic reload on needs them.
     * @maxLength 2000
     */
    consent_text?: string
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

export type BillingAiCreditsCheckoutRetrieveParams = {
    /**
     * Organization selected when this payment flow started.
     */
    organization_id: string
}

export type BillingAiCreditsHistoryRetrieveParams = {
    /**
     * How many entries to return, from 1 to 100.
     * @minimum 1
     * @maximum 100
     */
    limit?: number
    /**
     * How many of the newest entries to skip.
     * @minimum 0
     */
    offset?: number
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

export type BillingOrganizationAiCreditsCheckoutRetrieveParams = {
    /**
     * Organization selected when this payment flow started.
     */
    organization_id: string
}

export type BillingOrganizationAiCreditsHistoryRetrieveParams = {
    /**
     * How many entries to return, from 1 to 100.
     * @minimum 1
     * @maximum 100
     */
    limit?: number
    /**
     * How many of the newest entries to skip.
     * @minimum 0
     */
    offset?: number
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
