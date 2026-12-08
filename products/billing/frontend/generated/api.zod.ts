/**
 * Auto-generated Zod validation schemas from the Django backend OpenAPI schema.
 * To modify these schemas, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
import * as zod from 'zod'

export const BillingPartialUpdateBody = /* @__PURE__ */ zod.object({
    custom_limits_usd: zod
        .record(zod.string(), zod.number().nullable())
        .optional()
        .describe('Spend limit in USD for each product or usage key. Null removes the limit for that key.'),
    reset_limit_next_period: zod
        .string()
        .optional()
        .describe('Product type whose limit for the next billing period is removed.'),
})

export const BillingActivateCreateBody = /* @__PURE__ */ zod.object({
    organization_id: zod.uuid().describe('Organization selected when this payment flow started.'),
    products: zod.string().optional().describe('Product and plan keys to activate.'),
    intent_product: zod.string().optional().describe('Product that prompted the subscription upgrade.'),
    custom_limits_usd: zod.string().optional().describe('JSON-encoded custom product limits to apply on activation.'),
})

export const BillingActivateAuthorizeCreateBody = /* @__PURE__ */ zod.object({
    organization_id: zod.uuid().describe('Organization selected when this payment flow started.'),
})

export const BillingActivateAuthorizeStatusCreateBody = /* @__PURE__ */ zod.object({
    organization_id: zod.uuid().describe('Organization selected when this payment flow started.'),
    payment_intent_id: zod.string().nullish().describe('Stripe payment intent created for this organization.'),
})

export const BillingCouponsClaimCreateBody = /* @__PURE__ */ zod.object({
    code: zod
        .string()
        .optional()
        .describe('Coupon code to redeem. Give this or `campaign_slug`, never both. Needs billing access.'),
    campaign_slug: zod
        .string()
        .optional()
        .describe(
            'Slug of a campaign to redeem. Give this or `code`, never both. Any organization member can redeem an allowlisted campaign.'
        ),
})

export const BillingCreditsPurchaseCreateBody = /* @__PURE__ */ zod.object({
    annual_credit_amount_usd: zod.number().describe('Amount of credits in USD to buy for one year.'),
    collection_method: zod
        .string()
        .describe('How to pay: `charge_automatically` charges the card on file, `send_invoice` emails an invoice.'),
})

export const BillingDeactivateCreateBody = /* @__PURE__ */ zod.object({
    products: zod.string().describe('Comma-separated product types to unsubscribe from.'),
})

export const BillingLicensePartialUpdateBody = /* @__PURE__ */ zod.object({
    license: zod.string().optional().describe('License key to activate on this self-hosted instance.'),
})

export const BillingStartupsApplyCreateBody = /* @__PURE__ */ zod.object({
    organization_id: zod.uuid().describe('Organization that applies to the startup program.'),
    program: zod.string().describe('Program to apply to: `YC` or `startup`.'),
    yc_merch_count: zod.number().nullish().describe('Number of YC merch items the founders want.'),
    yc_verification_url: zod.string().nullish().describe('YC Bookface link that proves the founder is in YC.'),
    yc_batch: zod.string().nullish().describe('YC batch, for example `W25`.'),
    yc_proof_screenshot_url: zod.string().nullish().describe('Uploaded screenshot that proves the founder is in YC.'),
    raised: zod.string().nullish().describe('Total funding raised, in USD.'),
    incorporation_date: zod.iso.date().nullish().describe('Date the company was incorporated, as YYYY-MM-DD.'),
    referrer: zod.string().nullish().describe('Partner that referred the startup, in lowercase.'),
})

export const BillingSubscriptionSwitchPlanCreateBody = /* @__PURE__ */ zod.object({
    from_product_key: zod.string().describe('Product the organization is subscribed to now.'),
    from_plan_key: zod.string().describe('Plan the organization is subscribed to now.'),
    to_product_key: zod.string().describe('Product to switch to.'),
    to_plan_key: zod.string().describe('Plan to switch to.'),
})

export const BillingTrialsActivateCreateBody = /* @__PURE__ */ zod.object({
    type: zod.string().describe('Trial type: `autosubscribe` or `standard`.'),
    target: zod.string().describe('Product type or plan the trial is for.'),
})

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const BillingOrganizationPartialUpdateBody = /* @__PURE__ */ zod.object({
    custom_limits_usd: zod
        .record(zod.string(), zod.number().nullable())
        .optional()
        .describe('Spend limit in USD for each product or usage key. Null removes the limit for that key.'),
    reset_limit_next_period: zod
        .string()
        .optional()
        .describe('Product type whose limit for the next billing period is removed.'),
})

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const BillingOrganizationActivateCreateBody = /* @__PURE__ */ zod.object({
    organization_id: zod.uuid().describe('Organization selected when this payment flow started.'),
    products: zod.string().optional().describe('Product and plan keys to activate.'),
    intent_product: zod.string().optional().describe('Product that prompted the subscription upgrade.'),
    custom_limits_usd: zod.string().optional().describe('JSON-encoded custom product limits to apply on activation.'),
})

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const BillingOrganizationActivateAuthorizeCreateBody = /* @__PURE__ */ zod.object({
    organization_id: zod.uuid().describe('Organization selected when this payment flow started.'),
})

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const BillingOrganizationActivateAuthorizeStatusCreateBody = /* @__PURE__ */ zod.object({
    organization_id: zod.uuid().describe('Organization selected when this payment flow started.'),
    payment_intent_id: zod.string().nullish().describe('Stripe payment intent created for this organization.'),
})

export const billingAlertsCreateBodyNameMax = 160

export const billingAlertsCreateBodyThresholdPercentageRegExp = new RegExp('^-?\\d{0,6}(?:\\.\\d{0,2})?$')
export const billingAlertsCreateBodyThresholdValueRegExp = new RegExp('^-?\\d{0,14}(?:\\.\\d{0,6})?$')
export const billingAlertsCreateBodyBaselineWindowDaysMax = 90

export const billingAlertsCreateBodyDestinationChangesOneDeleteItemMax = 100

export const BillingAlertsCreateBody = /* @__PURE__ */ zod.object({
    name: zod.string().max(billingAlertsCreateBodyNameMax).describe('Display name for this billing alert.'),
    description: zod.string().optional().describe('Optional internal description.'),
    enabled: zod.boolean().optional().describe('Whether scheduled checks should evaluate this alert.'),
    metric: zod
        .enum(['spend', 'projected_spend'])
        .describe('\* `spend` - Spend\n\* `projected_spend` - Projected spend')
        .optional()
        .describe(
            'Billing-period total to evaluate: current spend so far, or projected period-end spend.\n\n\* `spend` - Spend\n\* `projected_spend` - Projected spend'
        ),
    threshold_type: zod
        .enum(['relative_increase', 'absolute_value', 'absolute_increase'])
        .describe(
            '\* `relative_increase` - Relative increase\n\* `absolute_value` - Absolute value\n\* `absolute_increase` - Absolute increase'
        )
        .optional()
        .describe(
            'Threshold rule type. The first version supports absolute value only.\n\n\* `relative_increase` - Relative increase\n\* `absolute_value` - Absolute value\n\* `absolute_increase` - Absolute increase'
        ),
    threshold_percentage: zod
        .stringFormat('decimal', billingAlertsCreateBodyThresholdPercentageRegExp)
        .nullish()
        .describe('Reserved for future increase-over-baseline rules. Not used by absolute value alerts.'),
    threshold_value: zod
        .stringFormat('decimal', billingAlertsCreateBodyThresholdValueRegExp)
        .nullish()
        .describe('Absolute value or absolute increase that triggers absolute threshold alerts.'),
    baseline_window_days: zod
        .number()
        .min(1)
        .max(billingAlertsCreateBodyBaselineWindowDaysMax)
        .optional()
        .describe('Reserved for future increase-over-baseline rules. Not used by absolute value alerts.'),
    snoozed_until: zod.iso
        .datetime({ offset: true })
        .nullish()
        .describe('ISO 8601 timestamp until which evaluation and notifications are snoozed, or null to resume.'),
    destination_changes: zod
        .object({
            delete: zod
                .array(zod.array(zod.uuid()).min(1).max(billingAlertsCreateBodyDestinationChangesOneDeleteItemMax))
                .optional(),
            create: zod
                .array(
                    zod.object({
                        type: zod
                            .enum(['slack', 'webhook', 'teams'])
                            .describe('\* `slack` - slack\n\* `webhook` - webhook\n\* `teams` - teams')
                            .describe(
                                'Destination type.\n\n\* `slack` - slack\n\* `webhook` - webhook\n\* `teams` - teams'
                            ),
                        slack_workspace_id: zod
                            .number()
                            .optional()
                            .describe('Slack integration ID in the alert execution project.'),
                        slack_channel_id: zod.string().optional().describe('Slack channel ID for alert delivery.'),
                        slack_channel_name: zod
                            .string()
                            .optional()
                            .describe('Optional Slack channel name shown in the UI.'),
                        webhook_url: zod
                            .url()
                            .optional()
                            .describe('HTTPS webhook URL for webhook or Microsoft Teams delivery.'),
                    })
                )
                .optional(),
        })
        .optional()
        .describe('Destination groups to create or delete in the same transaction as this configuration write.'),
})

export const billingAlertsUpdateBodyNameMax = 160

export const billingAlertsUpdateBodyThresholdPercentageRegExp = new RegExp('^-?\\d{0,6}(?:\\.\\d{0,2})?$')
export const billingAlertsUpdateBodyThresholdValueRegExp = new RegExp('^-?\\d{0,14}(?:\\.\\d{0,6})?$')
export const billingAlertsUpdateBodyBaselineWindowDaysMax = 90

export const billingAlertsUpdateBodyDestinationChangesOneDeleteItemMax = 100

export const BillingAlertsUpdateBody = /* @__PURE__ */ zod.object({
    name: zod.string().max(billingAlertsUpdateBodyNameMax).describe('Display name for this billing alert.'),
    description: zod.string().optional().describe('Optional internal description.'),
    enabled: zod.boolean().optional().describe('Whether scheduled checks should evaluate this alert.'),
    metric: zod
        .enum(['spend', 'projected_spend'])
        .describe('\* `spend` - Spend\n\* `projected_spend` - Projected spend')
        .optional()
        .describe(
            'Billing-period total to evaluate: current spend so far, or projected period-end spend.\n\n\* `spend` - Spend\n\* `projected_spend` - Projected spend'
        ),
    threshold_type: zod
        .enum(['relative_increase', 'absolute_value', 'absolute_increase'])
        .describe(
            '\* `relative_increase` - Relative increase\n\* `absolute_value` - Absolute value\n\* `absolute_increase` - Absolute increase'
        )
        .optional()
        .describe(
            'Threshold rule type. The first version supports absolute value only.\n\n\* `relative_increase` - Relative increase\n\* `absolute_value` - Absolute value\n\* `absolute_increase` - Absolute increase'
        ),
    threshold_percentage: zod
        .stringFormat('decimal', billingAlertsUpdateBodyThresholdPercentageRegExp)
        .nullish()
        .describe('Reserved for future increase-over-baseline rules. Not used by absolute value alerts.'),
    threshold_value: zod
        .stringFormat('decimal', billingAlertsUpdateBodyThresholdValueRegExp)
        .nullish()
        .describe('Absolute value or absolute increase that triggers absolute threshold alerts.'),
    baseline_window_days: zod
        .number()
        .min(1)
        .max(billingAlertsUpdateBodyBaselineWindowDaysMax)
        .optional()
        .describe('Reserved for future increase-over-baseline rules. Not used by absolute value alerts.'),
    snoozed_until: zod.iso
        .datetime({ offset: true })
        .nullish()
        .describe('ISO 8601 timestamp until which evaluation and notifications are snoozed, or null to resume.'),
    destination_changes: zod
        .object({
            delete: zod
                .array(zod.array(zod.uuid()).min(1).max(billingAlertsUpdateBodyDestinationChangesOneDeleteItemMax))
                .optional(),
            create: zod
                .array(
                    zod.object({
                        type: zod
                            .enum(['slack', 'webhook', 'teams'])
                            .describe('\* `slack` - slack\n\* `webhook` - webhook\n\* `teams` - teams')
                            .describe(
                                'Destination type.\n\n\* `slack` - slack\n\* `webhook` - webhook\n\* `teams` - teams'
                            ),
                        slack_workspace_id: zod
                            .number()
                            .optional()
                            .describe('Slack integration ID in the alert execution project.'),
                        slack_channel_id: zod.string().optional().describe('Slack channel ID for alert delivery.'),
                        slack_channel_name: zod
                            .string()
                            .optional()
                            .describe('Optional Slack channel name shown in the UI.'),
                        webhook_url: zod
                            .url()
                            .optional()
                            .describe('HTTPS webhook URL for webhook or Microsoft Teams delivery.'),
                    })
                )
                .optional(),
        })
        .optional()
        .describe('Destination groups to create or delete in the same transaction as this configuration write.'),
})

export const billingAlertsPartialUpdateBodyNameMax = 160

export const billingAlertsPartialUpdateBodyThresholdPercentageRegExp = new RegExp('^-?\\d{0,6}(?:\\.\\d{0,2})?$')
export const billingAlertsPartialUpdateBodyThresholdValueRegExp = new RegExp('^-?\\d{0,14}(?:\\.\\d{0,6})?$')
export const billingAlertsPartialUpdateBodyBaselineWindowDaysMax = 90

export const billingAlertsPartialUpdateBodyDestinationChangesOneDeleteItemMax = 100

export const BillingAlertsPartialUpdateBody = /* @__PURE__ */ zod.object({
    name: zod
        .string()
        .max(billingAlertsPartialUpdateBodyNameMax)
        .optional()
        .describe('Display name for this billing alert.'),
    description: zod.string().optional().describe('Optional internal description.'),
    enabled: zod.boolean().optional().describe('Whether scheduled checks should evaluate this alert.'),
    metric: zod
        .enum(['spend', 'projected_spend'])
        .describe('\* `spend` - Spend\n\* `projected_spend` - Projected spend')
        .optional()
        .describe(
            'Billing-period total to evaluate: current spend so far, or projected period-end spend.\n\n\* `spend` - Spend\n\* `projected_spend` - Projected spend'
        ),
    threshold_type: zod
        .enum(['relative_increase', 'absolute_value', 'absolute_increase'])
        .describe(
            '\* `relative_increase` - Relative increase\n\* `absolute_value` - Absolute value\n\* `absolute_increase` - Absolute increase'
        )
        .optional()
        .describe(
            'Threshold rule type. The first version supports absolute value only.\n\n\* `relative_increase` - Relative increase\n\* `absolute_value` - Absolute value\n\* `absolute_increase` - Absolute increase'
        ),
    threshold_percentage: zod
        .stringFormat('decimal', billingAlertsPartialUpdateBodyThresholdPercentageRegExp)
        .nullish()
        .describe('Reserved for future increase-over-baseline rules. Not used by absolute value alerts.'),
    threshold_value: zod
        .stringFormat('decimal', billingAlertsPartialUpdateBodyThresholdValueRegExp)
        .nullish()
        .describe('Absolute value or absolute increase that triggers absolute threshold alerts.'),
    baseline_window_days: zod
        .number()
        .min(1)
        .max(billingAlertsPartialUpdateBodyBaselineWindowDaysMax)
        .optional()
        .describe('Reserved for future increase-over-baseline rules. Not used by absolute value alerts.'),
    snoozed_until: zod.iso
        .datetime({ offset: true })
        .nullish()
        .describe('ISO 8601 timestamp until which evaluation and notifications are snoozed, or null to resume.'),
    destination_changes: zod
        .object({
            delete: zod
                .array(
                    zod.array(zod.uuid()).min(1).max(billingAlertsPartialUpdateBodyDestinationChangesOneDeleteItemMax)
                )
                .optional(),
            create: zod
                .array(
                    zod.object({
                        type: zod
                            .enum(['slack', 'webhook', 'teams'])
                            .describe('\* `slack` - slack\n\* `webhook` - webhook\n\* `teams` - teams')
                            .describe(
                                'Destination type.\n\n\* `slack` - slack\n\* `webhook` - webhook\n\* `teams` - teams'
                            ),
                        slack_workspace_id: zod
                            .number()
                            .optional()
                            .describe('Slack integration ID in the alert execution project.'),
                        slack_channel_id: zod.string().optional().describe('Slack channel ID for alert delivery.'),
                        slack_channel_name: zod
                            .string()
                            .optional()
                            .describe('Optional Slack channel name shown in the UI.'),
                        webhook_url: zod
                            .url()
                            .optional()
                            .describe('HTTPS webhook URL for webhook or Microsoft Teams delivery.'),
                    })
                )
                .optional(),
        })
        .optional()
        .describe('Destination groups to create or delete in the same transaction as this configuration write.'),
})

/**
 * Create a notification destination for this alert. One HogFunction is created per alert event kind.
 */
export const BillingAlertsDestinationsCreateBody = /* @__PURE__ */ zod.object({
    type: zod
        .enum(['slack', 'webhook', 'teams'])
        .describe('\* `slack` - slack\n\* `webhook` - webhook\n\* `teams` - teams')
        .describe('Destination type.\n\n\* `slack` - slack\n\* `webhook` - webhook\n\* `teams` - teams'),
    slack_workspace_id: zod.number().optional().describe('Slack integration ID in the alert execution project.'),
    slack_channel_id: zod.string().optional().describe('Slack channel ID for alert delivery.'),
    slack_channel_name: zod.string().optional().describe('Optional Slack channel name shown in the UI.'),
    webhook_url: zod.url().optional().describe('HTTPS webhook URL for webhook or Microsoft Teams delivery.'),
})

/**
 * Delete a notification destination by deleting its HogFunction group atomically.
 */
export const billingAlertsDestinationsDeleteCreateBodyHogFunctionIdsMax = 100

export const BillingAlertsDestinationsDeleteCreateBody = /* @__PURE__ */ zod.object({
    hog_function_ids: zod
        .array(zod.uuid())
        .min(1)
        .max(billingAlertsDestinationsDeleteCreateBodyHogFunctionIdsMax)
        .describe('HogFunction IDs to delete as one atomic destination group.'),
})

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const BillingOrganizationCouponsClaimCreateBody = /* @__PURE__ */ zod.object({
    code: zod
        .string()
        .optional()
        .describe('Coupon code to redeem. Give this or `campaign_slug`, never both. Needs billing access.'),
    campaign_slug: zod
        .string()
        .optional()
        .describe(
            'Slug of a campaign to redeem. Give this or `code`, never both. Any organization member can redeem an allowlisted campaign.'
        ),
})

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const BillingOrganizationCreditsPurchaseCreateBody = /* @__PURE__ */ zod.object({
    annual_credit_amount_usd: zod.number().describe('Amount of credits in USD to buy for one year.'),
    collection_method: zod
        .string()
        .describe('How to pay: `charge_automatically` charges the card on file, `send_invoice` emails an invoice.'),
})

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const BillingOrganizationDeactivateCreateBody = /* @__PURE__ */ zod.object({
    products: zod.string().describe('Comma-separated product types to unsubscribe from.'),
})

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const BillingOrganizationLicensePartialUpdateBody = /* @__PURE__ */ zod.object({
    license: zod.string().optional().describe('License key to activate on this self-hosted instance.'),
})

/**
 * Runs PostHog's build-vs-buy cost model on the organization's own usage, bill and price tiers. It reads only, despite the POST.
 * @summary Estimate what building or self-hosting would cost against PostHog
 */
export const billingSelfBuildCostCreateBodyProductsReplacedMax = 3

export const billingSelfBuildCostCreateBodyEventsPerMonthMin = 0
export const billingSelfBuildCostCreateBodyEventsPerMonthMax = 1000000000000000

export const billingSelfBuildCostCreateBodyRecordingsPerMonthMin = 0
export const billingSelfBuildCostCreateBodyRecordingsPerMonthMax = 1000000000000000

export const billingSelfBuildCostCreateBodyFeatureFlagRequestsPerMonthMin = 0
export const billingSelfBuildCostCreateBodyFeatureFlagRequestsPerMonthMax = 1000000000000000

export const billingSelfBuildCostCreateBodyRetentionMonthsMax = 120

export const billingSelfBuildCostCreateBodyEngineerCostPerYearUsdMax = 10000000

export const billingSelfBuildCostCreateBodyEngineerCountryRegExp = new RegExp('^[A-Za-z]{2}$')
export const billingSelfBuildCostCreateBodyBuildEngineerMonthsMin = 0
export const billingSelfBuildCostCreateBodyBuildEngineerMonthsMax = 10000

export const billingSelfBuildCostCreateBodyMaintenanceFteMin = 0
export const billingSelfBuildCostCreateBodyMaintenanceFteMax = 1000

export const billingSelfBuildCostCreateBodyInfraMonthlyUsdMin = 0
export const billingSelfBuildCostCreateBodyInfraMonthlyUsdMax = 1000000000

export const billingSelfBuildCostCreateBodyStorageMonthlyUsdMin = 0
export const billingSelfBuildCostCreateBodyStorageMonthlyUsdMax = 1000000000

export const billingSelfBuildCostCreateBodyMobilePlatformsMin = 0
export const billingSelfBuildCostCreateBodyMobilePlatformsMax = 2

export const billingSelfBuildCostCreateBodyFlagNeedsMax = 3

export const billingSelfBuildCostCreateBodySamplingRateMin = 0.01
export const billingSelfBuildCostCreateBodySamplingRateMax = 1

export const billingSelfBuildCostCreateBodyDropEventsShareMin = 0
export const billingSelfBuildCostCreateBodyDropEventsShareMax = 0.99

export const billingSelfBuildCostCreateBodyEventsShareReplacedMin = 0.01
export const billingSelfBuildCostCreateBodyEventsShareReplacedMax = 1

export const billingSelfBuildCostCreateBodyPersonProcessingExtraFteMin = 0
export const billingSelfBuildCostCreateBodyPersonProcessingExtraFteMax = 100

export const billingSelfBuildCostCreateBodyPersonProcessingExtraBuildMonthsMin = 0
export const billingSelfBuildCostCreateBodyPersonProcessingExtraBuildMonthsMax = 600

export const billingSelfBuildCostCreateBodyPersonProcessingComputeFactorMax = 10

export const billingSelfBuildCostCreateBodyPrepaidCreditDiscountMin = 0
export const billingSelfBuildCostCreateBodyPrepaidCreditDiscountMax = 0.99

export const BillingSelfBuildCostCreateBody = /* @__PURE__ */ zod
    .object({
        products_replaced: zod
            .array(
                zod
                    .enum(['product_analytics', 'session_replay', 'feature_flags'])
                    .describe(
                        '\* `product_analytics` - Product analytics\n\* `session_replay` - Session replay\n\* `feature_flags` - Feature flags'
                    )
            )
            .max(billingSelfBuildCostCreateBodyProductsReplacedMax)
            .optional()
            .describe(
                "The PostHog products the build or self-host would replace. Omit to use every product with spend on the organization's current bill. Pass it when the user asks about fewer products."
            ),
        option: zod
            .enum(['build', 'self_host'])
            .describe('\* `build` - Build their own\n\* `self_host` - Self-host PostHog')
            .optional()
            .describe(
                'build: replace PostHog with their own system. self_host: run PostHog on their own infrastructure. Defaults to build. Use self_host only when the user asks about self-hosting.\n\n\* `build` - Build their own\n\* `self_host` - Self-host PostHog'
            ),
        events_per_month: zod
            .number()
            .min(billingSelfBuildCostCreateBodyEventsPerMonthMin)
            .max(billingSelfBuildCostCreateBodyEventsPerMonthMax)
            .optional()
            .describe(
                "Events a month. Omit to use this billing period's projected events from the organization's bill."
            ),
        recordings_per_month: zod
            .number()
            .min(billingSelfBuildCostCreateBodyRecordingsPerMonthMin)
            .max(billingSelfBuildCostCreateBodyRecordingsPerMonthMax)
            .optional()
            .describe('Web and mobile recordings a month. Omit to use the projected recordings from the bill.'),
        feature_flag_requests_per_month: zod
            .number()
            .min(billingSelfBuildCostCreateBodyFeatureFlagRequestsPerMonthMin)
            .max(billingSelfBuildCostCreateBodyFeatureFlagRequestsPerMonthMax)
            .optional()
            .describe('Feature flag requests a month. Omit to use the projected requests from the bill.'),
        retention_months: zod
            .number()
            .min(1)
            .max(billingSelfBuildCostCreateBodyRetentionMonthsMax)
            .optional()
            .describe(
                'Months of data the team needs to keep. Recorded with the estimate but not priced: pass storage_monthly_usd to price storage.'
            ),
        engineer_cost_per_year_usd: zod
            .number()
            .min(1)
            .max(billingSelfBuildCostCreateBodyEngineerCostPerYearUsdMax)
            .optional()
            .describe(
                'What one engineer costs the company a year, all in (salary, taxes, benefits, equipment), in USD. Omit to use the default for engineer_location.'
            ),
        engineer_location: zod
            .enum([
                'united_states',
                'canada_uk_australia',
                'western_northern_europe',
                'eastern_europe_latin_america',
                'india_southeast_asia',
            ])
            .describe(
                '\* `united_states` - United States\n\* `canada_uk_australia` - Canada, UK, Australia\n\* `western_northern_europe` - Western and Northern Europe\n\* `eastern_europe_latin_america` - Eastern Europe, Latin America\n\* `india_southeast_asia` - India, Southeast Asia'
            )
            .optional()
            .describe(
                'Where the engineers are based, or would be hired. Picks the engineer cost default.\n\n\* `united_states` - United States\n\* `canada_uk_australia` - Canada, UK, Australia\n\* `western_northern_europe` - Western and Northern Europe\n\* `eastern_europe_latin_america` - Eastern Europe, Latin America\n\* `india_southeast_asia` - India, Southeast Asia'
            ),
        engineer_country: zod
            .string()
            .regex(billingSelfBuildCostCreateBodyEngineerCountryRegExp)
            .optional()
            .describe(
                "ISO 3166-1 alpha-2 code of the country where the engineers are based or would be hired, for example DE. Picks engineer_location when the country sits in one row of the guide's table. A country in no row is treated as unknown, and the response says so: then pass engineer_location with the closest match. Ignored when engineer_location or engineer_cost_per_year_usd is given."
            ),
        build_engineer_months: zod
            .number()
            .min(billingSelfBuildCostCreateBodyBuildEngineerMonthsMin)
            .max(billingSelfBuildCostCreateBodyBuildEngineerMonthsMax)
            .optional()
            .describe(
                "Engineer-months to build or set up the alternative. Omit to use the guide's default. Pass 0 to check the result when the user expects a very fast build."
            ),
        maintenance_fte: zod
            .number()
            .min(billingSelfBuildCostCreateBodyMaintenanceFteMin)
            .max(billingSelfBuildCostCreateBodyMaintenanceFteMax)
            .optional()
            .describe(
                "The team's own estimate of ongoing headcount, in full-time engineers, including on-call. Omit to use the guide's staffing default for the volume."
            ),
        infra_monthly_usd: zod
            .number()
            .min(billingSelfBuildCostCreateBodyInfraMonthlyUsdMin)
            .max(billingSelfBuildCostCreateBodyInfraMonthlyUsdMax)
            .optional()
            .describe(
                "Monthly infrastructure cost of the alternative, in USD. Omit to use the guide's default, which exists only for events."
            ),
        storage_monthly_usd: zod
            .number()
            .min(billingSelfBuildCostCreateBodyStorageMonthlyUsdMin)
            .max(billingSelfBuildCostCreateBodyStorageMonthlyUsdMax)
            .optional()
            .describe(
                "Monthly storage cost in USD, on top of infra_monthly_usd. The infrastructure default already includes storage, so pass this only with the team's own figure."
            ),
        replay_search: zod
            .enum(['two_step', 'native'])
            .describe('\* `two_step` - Two-step search\n\* `native` - Native search')
            .optional()
            .describe(
                'Session replay only. two_step: another analytics tool finds sessions. native: filtering inside the replay tool. Defaults to two_step.\n\n\* `two_step` - Two-step search\n\* `native` - Native search'
            ),
        mobile_platforms: zod
            .number()
            .min(billingSelfBuildCostCreateBodyMobilePlatformsMin)
            .max(billingSelfBuildCostCreateBodyMobilePlatformsMax)
            .optional()
            .describe(
                'Session replay only. Mobile platforms (iOS, Android) a replay build must record. Defaults to 0.'
            ),
        flag_needs: zod
            .array(
                zod
                    .enum(['toggles', 'stored_properties', 'flag_call_events'])
                    .describe(
                        '\* `toggles` - Toggles, rollouts and targeting on sent properties\n\* `stored_properties` - Stored person and group properties and static cohorts\n\* `flag_call_events` - Flag call events for analysis'
                    )
            )
            .max(billingSelfBuildCostCreateBodyFlagNeedsMax)
            .optional()
            .describe(
                'Feature flags only. What the flag build must do. toggles is always included. Defaults to toggles only.'
            ),
        sampling_rate: zod
            .number()
            .min(billingSelfBuildCostCreateBodySamplingRateMin)
            .max(billingSelfBuildCostCreateBodySamplingRateMax)
            .optional()
            .describe(
                "Share of events and recordings the user would keep with sampling, between 0.01 and 1. Used to price the sampling reduction on the organization's own tiers."
            ),
        drop_events_share: zod
            .number()
            .min(billingSelfBuildCostCreateBodyDropEventsShareMin)
            .max(billingSelfBuildCostCreateBodyDropEventsShareMax)
            .optional()
            .describe(
                "Share of events the user could stop sending because nobody uses them. Used to price that reduction on the organization's own tiers."
            ),
        events_share_replaced: zod
            .number()
            .min(billingSelfBuildCostCreateBodyEventsShareReplacedMin)
            .max(billingSelfBuildCostCreateBodyEventsShareReplacedMax)
            .optional()
            .describe(
                "Share of events the build would take over, between 0.01 and 1, when the user keeps the rest on PostHog. Defaults to 1. The build is sized for that share, and the events left on PostHog are priced on the organization's tiers."
            ),
        person_processing: zod
            .boolean()
            .optional()
            .describe(
                'Whether the build needs person processing: identified users, person properties, and joining anonymous activity to logged-in users. Ask the user. Omit to use the share of identified events on the bill. True prices identified events at twice the compute by default and keeps them on the PostHog side. False leaves persons out of both sides.'
            ),
        person_processing_extra_fte: zod
            .number()
            .min(billingSelfBuildCostCreateBodyPersonProcessingExtraFteMin)
            .max(billingSelfBuildCostCreateBodyPersonProcessingExtraFteMax)
            .optional()
            .describe(
                "The team's estimate of extra ongoing headcount for person processing. Has no default, so the estimate leaves it out when omitted. Ask the team."
            ),
        person_processing_extra_build_months: zod
            .number()
            .min(billingSelfBuildCostCreateBodyPersonProcessingExtraBuildMonthsMin)
            .max(billingSelfBuildCostCreateBodyPersonProcessingExtraBuildMonthsMax)
            .optional()
            .describe(
                "The team's estimate of extra engineer-months to build person processing. Has no default. Ask the team."
            ),
        person_processing_compute_factor: zod
            .number()
            .min(1)
            .max(billingSelfBuildCostCreateBodyPersonProcessingComputeFactorMax)
            .optional()
            .describe(
                "How many times the compute of an anonymous event an event with person processing needs. Defaults to 2, a planning figure. Pass the team's own figure when they have one."
            ),
        prepaid_credit_discount: zod
            .number()
            .min(billingSelfBuildCostCreateBodyPrepaidCreditDiscountMin)
            .max(billingSelfBuildCostCreateBodyPrepaidCreditDiscountMax)
            .optional()
            .describe(
                'The discount an annual plan got on its prepaid credits, as a share: 0.2 for 20%. The bill shows usage before this discount, so without it the PostHog cost of an annual plan is too high. When the caveats say the organization is on an annual plan, ask the user for the discount and pass it.'
            ),
    })
    .describe(
        "Every field is optional. A missing field comes from the organization's billing, or else from the\ndefaults in PostHog's build-vs-buy guide, and the response labels which."
    )

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const BillingOrganizationStartupsApplyCreateBody = /* @__PURE__ */ zod.object({
    organization_id: zod.uuid().describe('Organization that applies to the startup program.'),
    program: zod.string().describe('Program to apply to: `YC` or `startup`.'),
    yc_merch_count: zod.number().nullish().describe('Number of YC merch items the founders want.'),
    yc_verification_url: zod.string().nullish().describe('YC Bookface link that proves the founder is in YC.'),
    yc_batch: zod.string().nullish().describe('YC batch, for example `W25`.'),
    yc_proof_screenshot_url: zod.string().nullish().describe('Uploaded screenshot that proves the founder is in YC.'),
    raised: zod.string().nullish().describe('Total funding raised, in USD.'),
    incorporation_date: zod.iso.date().nullish().describe('Date the company was incorporated, as YYYY-MM-DD.'),
    referrer: zod.string().nullish().describe('Partner that referred the startup, in lowercase.'),
})

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const BillingOrganizationSubscriptionSwitchPlanCreateBody = /* @__PURE__ */ zod.object({
    from_product_key: zod.string().describe('Product the organization is subscribed to now.'),
    from_plan_key: zod.string().describe('Plan the organization is subscribed to now.'),
    to_product_key: zod.string().describe('Product to switch to.'),
    to_plan_key: zod.string().describe('Plan to switch to.'),
})

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const BillingOrganizationTrialsActivateCreateBody = /* @__PURE__ */ zod.object({
    type: zod.string().describe('Trial type: `autosubscribe` or `standard`.'),
    target: zod.string().describe('Product type or plan the trial is for.'),
})
