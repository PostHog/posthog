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

/**
 * Create a billing alert. It is checked every hour against the organization's billing-period total. Billing data can lag, because usage reports settle once a day.
 */
export const billingAlertsCreateBodyNameMax = 160

export const billingAlertsCreateBodyEnabledDefault = true
export const billingAlertsCreateBodyThresholdValueRegExp = new RegExp('^-?\\d{0,14}(?:\\.\\d{0,6})?$')
export const billingAlertsCreateBodyDestinationChangesOneDeleteMax = 100

export const BillingAlertsCreateBody = /* @__PURE__ */ zod
    .object({
        name: zod.string().max(billingAlertsCreateBodyNameMax).describe('Display name for this billing alert.'),
        enabled: zod
            .boolean()
            .default(billingAlertsCreateBodyEnabledDefault)
            .describe('Whether the hourly check evaluates this alert.'),
        metric: zod
            .enum(['spend', 'projected_spend'])
            .describe('\* `spend` - Spend\n\* `projected_spend` - Projected spend')
            .describe(
                "Billing-period total to evaluate: spend is the current period's total so far, projected_spend is the projected period-end total with billing limits applied. Both are after discount.\n\n\* `spend` - Spend\n\* `projected_spend` - Projected spend"
            ),
        threshold_value: zod
            .stringFormat('decimal', billingAlertsCreateBodyThresholdValueRegExp)
            .describe('Amount in USD. The alert fires when the billing-period total reaches it.'),
        destination_changes: zod
            .object({
                delete: zod
                    .array(zod.uuid())
                    .max(billingAlertsCreateBodyDestinationChangesOneDeleteMax)
                    .optional()
                    .describe('IDs of destinations to remove. An ID of another alert is ignored.'),
                create: zod
                    .array(
                        zod.object({
                            type: zod
                                .enum(['slack', 'webhook', 'teams'])
                                .describe('\* `slack` - Slack\n\* `webhook` - Webhook\n\* `teams` - Microsoft Teams')
                                .describe(
                                    'Destination type.\n\n\* `slack` - Slack\n\* `webhook` - Webhook\n\* `teams` - Microsoft Teams'
                                ),
                            slack_workspace_id: zod
                                .number()
                                .optional()
                                .describe("Slack integration ID in the alert's home project."),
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
                    .optional()
                    .describe('Destinations to add, at most 5 per alert.'),
            })
            .optional()
            .describe('Destinations to add or remove in the same transaction as this write.'),
    })
    .describe('A billing alert, read from and written to its platform row.')

/**
 * Change the supplied fields of a billing alert, and add or remove destinations in the same transaction.
 */
export const billingAlertsPartialUpdateBodyNameMax = 160

export const billingAlertsPartialUpdateBodyEnabledDefault = true
export const billingAlertsPartialUpdateBodyThresholdValueRegExp = new RegExp('^-?\\d{0,14}(?:\\.\\d{0,6})?$')
export const billingAlertsPartialUpdateBodyDestinationChangesOneDeleteMax = 100

export const BillingAlertsPartialUpdateBody = /* @__PURE__ */ zod
    .object({
        name: zod
            .string()
            .max(billingAlertsPartialUpdateBodyNameMax)
            .optional()
            .describe('Display name for this billing alert.'),
        enabled: zod
            .boolean()
            .default(billingAlertsPartialUpdateBodyEnabledDefault)
            .describe('Whether the hourly check evaluates this alert.'),
        metric: zod
            .enum(['spend', 'projected_spend'])
            .describe('\* `spend` - Spend\n\* `projected_spend` - Projected spend')
            .optional()
            .describe(
                "Billing-period total to evaluate: spend is the current period's total so far, projected_spend is the projected period-end total with billing limits applied. Both are after discount.\n\n\* `spend` - Spend\n\* `projected_spend` - Projected spend"
            ),
        threshold_value: zod
            .stringFormat('decimal', billingAlertsPartialUpdateBodyThresholdValueRegExp)
            .optional()
            .describe('Amount in USD. The alert fires when the billing-period total reaches it.'),
        destination_changes: zod
            .object({
                delete: zod
                    .array(zod.uuid())
                    .max(billingAlertsPartialUpdateBodyDestinationChangesOneDeleteMax)
                    .optional()
                    .describe('IDs of destinations to remove. An ID of another alert is ignored.'),
                create: zod
                    .array(
                        zod.object({
                            type: zod
                                .enum(['slack', 'webhook', 'teams'])
                                .describe('\* `slack` - Slack\n\* `webhook` - Webhook\n\* `teams` - Microsoft Teams')
                                .describe(
                                    'Destination type.\n\n\* `slack` - Slack\n\* `webhook` - Webhook\n\* `teams` - Microsoft Teams'
                                ),
                            slack_workspace_id: zod
                                .number()
                                .optional()
                                .describe("Slack integration ID in the alert's home project."),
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
                    .optional()
                    .describe('Destinations to add, at most 5 per alert.'),
            })
            .optional()
            .describe('Destinations to add or remove in the same transaction as this write.'),
    })
    .describe('A billing alert, read from and written to its platform row.')

/**
 * Mute a billing alert until a time, or clear the mute. A firing ends when the mute starts.
 */
export const BillingAlertsMuteCreateBody = /* @__PURE__ */ zod.object({
    until: zod.iso
        .datetime({ offset: true })
        .nullable()
        .describe(
            'When the mute ends: in the future and at most 30 days away. Null clears the mute. The alert keeps being checked while muted, but sends nothing.'
        ),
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
