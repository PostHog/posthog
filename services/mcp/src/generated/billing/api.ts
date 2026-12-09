/**
 * Auto-generated from the Django backend OpenAPI schema.
 * MCP service uses these Zod schemas for generated tool handlers.
 * To regenerate: hogli build:openapi
 *
 * PostHog API - MCP 24 enabled ops
 * OpenAPI spec version: 1.0.0
 */
import * as zod from 'zod'

export const BillingListQueryParams = () => zod.object({
    include_forecasting: zod.boolean().nullish().describe('Whether to include usage forecasting.'),
    organization_id: zod.string().optional().describe('Explicit organization to refresh after payment.'),
})

/**
 * Endpoint to fetch spend data (proxy to billing service).
 */
export const billingSpendRetrieveQueryAfterMax = 512

export const billingSpendRetrieveQueryPageSizeMax = 1000

export const billingSpendRetrieveQueryTopProjectsMax = 200

export const BillingSpendRetrieveQueryParams = () => zod.object({
    after: zod
        .string()
        .max(billingSpendRetrieveQueryAfterMax)
        .nullish()
        .describe('The `next` cursor from the previous page. Opaque. Ignored without page_size.'),
    breakdowns: zod
        .string()
        .nullish()
        .describe(
            'JSON-encoded array of breakdown dimensions. Valid values are \"type\" and \"team\", for example [\"type\",\"team\"]. Omit for a single aggregate series.'
        ),
    end_date: zod
        .string()
        .nullish()
        .describe(
            'End date (YYYY-MM-DD, UTC), inclusive. Defaults to yesterday if both dates are omitted, or today if only start_date is provided.'
        ),
    interval: zod.string().nullish(),
    page_size: zod
        .number()
        .min(1)
        .max(billingSpendRetrieveQueryPageSizeMax)
        .nullish()
        .describe(
            'Return at most this many series, ranked by total, with a `next` cursor for the page after. A caller that pages never approaches the size this endpoint refuses oversized breakdowns at. Requires a project breakdown.'
        ),
    start_date: zod
        .string()
        .nullish()
        .describe(
            'Start date (YYYY-MM-DD, UTC), or \"all\" for 2020-01-01. If both dates are omitted, defaults to 30 days ago.'
        ),
    team_ids: zod
        .string()
        .nullish()
        .describe(
            'JSON-encoded array of numeric team\/project IDs to filter on, for example [1,2]. Omit for all projects available to the caller. Full billing-access callers can read all organization projects; member read-only callers are limited to visible projects and any project scope on their token.'
        ),
    top_projects: zod
        .number()
        .min(1)
        .max(billingSpendRetrieveQueryTopProjectsMax)
        .nullish()
        .describe(
            "With a project breakdown, return only this many highest-usage projects and fold the rest into a single 'all other projects' series, so the totals still reconcile. Omit it to get every project."
        ),
    usage_types: zod
        .string()
        .nullish()
        .describe(
            'JSON-encoded array of usage type identifiers to filter on. Valid values: event_count_in_period, exceptions_captured_in_period, recording_count_in_period, rows_synced_in_period, free_historical_rows_synced_in_period, survey_responses_count_in_period, mobile_recording_count_in_period, mobile_billable_recording_count_in_period, billable_feature_flag_requests_count_in_period, enhanced_persons_event_count_in_period, ai_event_count_in_period, cdp_billable_invocations_in_period, rows_exported_in_period, ai_credits_used_in_period, signals_credits_used_in_period, signals_spend_credits_used_in_period, posthog_code_credits_used_in_period, posthog_code_token_credits_used_in_period, sandbox_compute_credits_used_in_period, sandbox_compute_cpu_millicore_seconds_in_period, sandbox_compute_memory_mib_seconds_in_period, workflow_emails_sent_in_period, workflow_billable_invocations_in_period, logs_and_traces_mb_in_period, logs_mb_in_period, apm_tracing_mb_in_period, logs_retention_30d_mb_in_period, logs_retention_mb_days_in_period, replay_vision_credits_used_in_period, mcp_event_count_in_period, data_pipelines, group_analytics. E.g. [\"event_count_in_period\",\"recording_count_in_period\"]. Omit for all types.'
        ),
})

export const billingUsageRetrieveQueryAfterMax = 512

export const billingUsageRetrieveQueryPageSizeMax = 1000

export const billingUsageRetrieveQueryTopProjectsMax = 200

export const BillingUsageRetrieveQueryParams = () => zod.object({
    after: zod
        .string()
        .max(billingUsageRetrieveQueryAfterMax)
        .nullish()
        .describe('The `next` cursor from the previous page. Opaque. Ignored without page_size.'),
    breakdowns: zod
        .string()
        .nullish()
        .describe(
            'JSON-encoded array of breakdown dimensions. Valid values are \"type\" and \"team\", for example [\"type\",\"team\"]. Omit for a single aggregate series.'
        ),
    end_date: zod
        .string()
        .nullish()
        .describe(
            'End date (YYYY-MM-DD, UTC), inclusive. Defaults to yesterday if both dates are omitted, or today if only start_date is provided.'
        ),
    interval: zod.string().nullish(),
    page_size: zod
        .number()
        .min(1)
        .max(billingUsageRetrieveQueryPageSizeMax)
        .nullish()
        .describe(
            'Return at most this many series, ranked by total, with a `next` cursor for the page after. A caller that pages never approaches the size this endpoint refuses oversized breakdowns at. Requires a project breakdown.'
        ),
    start_date: zod
        .string()
        .nullish()
        .describe(
            'Start date (YYYY-MM-DD, UTC), or \"all\" for 2020-01-01. If both dates are omitted, defaults to 30 days ago.'
        ),
    team_ids: zod
        .string()
        .nullish()
        .describe(
            'JSON-encoded array of numeric team\/project IDs to filter on, for example [1,2]. Omit for all projects available to the caller. Full billing-access callers can read all organization projects; member read-only callers are limited to visible projects and any project scope on their token.'
        ),
    top_projects: zod
        .number()
        .min(1)
        .max(billingUsageRetrieveQueryTopProjectsMax)
        .nullish()
        .describe(
            "With a project breakdown, return only this many highest-usage projects and fold the rest into a single 'all other projects' series, so the totals still reconcile. Omit it to get every project."
        ),
    usage_types: zod
        .string()
        .nullish()
        .describe(
            'JSON-encoded array of usage type identifiers to filter on. Valid values: event_count_in_period, exceptions_captured_in_period, recording_count_in_period, rows_synced_in_period, free_historical_rows_synced_in_period, survey_responses_count_in_period, mobile_recording_count_in_period, mobile_billable_recording_count_in_period, billable_feature_flag_requests_count_in_period, enhanced_persons_event_count_in_period, ai_event_count_in_period, cdp_billable_invocations_in_period, rows_exported_in_period, ai_credits_used_in_period, signals_credits_used_in_period, signals_spend_credits_used_in_period, posthog_code_credits_used_in_period, posthog_code_token_credits_used_in_period, sandbox_compute_credits_used_in_period, sandbox_compute_cpu_millicore_seconds_in_period, sandbox_compute_memory_mib_seconds_in_period, workflow_emails_sent_in_period, workflow_billable_invocations_in_period, logs_and_traces_mb_in_period, logs_mb_in_period, apm_tracing_mb_in_period, logs_retention_30d_mb_in_period, logs_retention_mb_days_in_period, replay_vision_credits_used_in_period, mcp_event_count_in_period, data_pipelines, group_analytics. E.g. [\"event_count_in_period\",\"recording_count_in_period\"]. Omit for all types.'
        ),
})

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary Get the features the organization's plans include
 */
export const BillingFeaturesRetrieveParams = () => zod.object({
    organization_id: zod
        .string()
        .describe(
            "ID of the organization you're trying to access. To find the ID of the organization, make a call to \/api\/organizations\/."
        ),
})

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary Get the forecast for the rest of the billing period
 */
export const BillingForecastRetrieveParams = () => zod.object({
    organization_id: zod
        .string()
        .describe(
            "ID of the organization you're trying to access. To find the ID of the organization, make a call to \/api\/organizations\/."
        ),
})

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary Get the organization's spend limits
 */
export const BillingLimitsRetrieveParams = () => zod.object({
    organization_id: zod
        .string()
        .describe(
            "ID of the organization you're trying to access. To find the ID of the organization, make a call to \/api\/organizations\/."
        ),
})

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary Get one product
 */
export const BillingProductsRetrieveParams = () => zod.object({
    organization_id: zod
        .string()
        .describe(
            "ID of the organization you're trying to access. To find the ID of the organization, make a call to \/api\/organizations\/."
        ),
    product_key: zod.string().describe("The product's key."),
})

export const billingProductsRetrieveQueryIncludePlansDefault = false

export const BillingProductsRetrieveQueryParams = () => zod.object({
    include_plans: zod
        .boolean()
        .default(billingProductsRetrieveQueryIncludePlansDefault)
        .describe('Add the `plans` list to each product and add-on. Most of the payload.'),
})

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary Get every product in summary
 */
export const BillingProductsSummaryRetrieveParams = () => zod.object({
    organization_id: zod
        .string()
        .describe(
            "ID of the organization you're trying to access. To find the ID of the organization, make a call to \/api\/organizations\/."
        ),
})

/**
 * Every project the organization has reported usage for, deleted ones included, so a caller knows which ids a project breakdown or a team_ids filter can name. Below full billing access the list is the projects the caller can see.
 * @summary List the projects with usage
 */
export const BillingProjectListParams = () => zod.object({
    organization_id: zod
        .string()
        .describe(
            "ID of the organization you're trying to access. To find the ID of the organization, make a call to \/api\/organizations\/."
        ),
})

/**
 * Runs PostHog's build-vs-buy cost model on the organization's own usage, bill and price tiers. It reads only, despite the POST.
 * @summary Estimate what building or self-hosting would cost against PostHog
 */
export const BillingSelfBuildCostCreateParams = () => zod.object({
    organization_id: zod
        .string()
        .describe(
            "ID of the organization you're trying to access. To find the ID of the organization, make a call to \/api\/organizations\/."
        ),
})

export const billingSelfBuildCostCreateBodyProductsReplacedMax = 3

export const billingSelfBuildCostCreateBodyEventsPerMonthMin = 0
export const billingSelfBuildCostCreateBodyEventsPerMonthMax = 2147483647

export const billingSelfBuildCostCreateBodyRecordingsPerMonthMin = 0
export const billingSelfBuildCostCreateBodyRecordingsPerMonthMax = 2147483647

export const billingSelfBuildCostCreateBodyFeatureFlagRequestsPerMonthMin = 0
export const billingSelfBuildCostCreateBodyFeatureFlagRequestsPerMonthMax = 2147483647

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

export const BillingSelfBuildCostCreateBody = () => zod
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
    })
    .describe(
        "Every field is optional. A missing field comes from the organization's billing, or else from the\ndefaults in PostHog's build-vs-buy guide, and the response labels which."
    )

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary Get spend so far this billing period
 */
export const BillingSpendSummaryRetrieveParams = () => zod.object({
    organization_id: zod
        .string()
        .describe(
            "ID of the organization you're trying to access. To find the ID of the organization, make a call to \/api\/organizations\/."
        ),
})

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary Spend over time
 */
export const BillingSpendTimeseriesRetrieveParams = () => zod.object({
    organization_id: zod
        .string()
        .describe(
            "ID of the organization you're trying to access. To find the ID of the organization, make a call to \/api\/organizations\/."
        ),
})

export const billingSpendTimeseriesRetrieveQueryCursorMax = 512

export const billingSpendTimeseriesRetrieveQueryLimitMax = 1000

export const billingSpendTimeseriesRetrieveQueryTopProjectsMax = 200

export const BillingSpendTimeseriesRetrieveQueryParams = () => zod.object({
    breakdowns: zod
        .string()
        .nullish()
        .describe(
            'JSON-encoded array of breakdown dimensions. Valid values are \"type\" and \"team\", for example [\"type\",\"team\"]. Omit for a single aggregate series.'
        ),
    cursor: zod
        .string()
        .max(billingSpendTimeseriesRetrieveQueryCursorMax)
        .nullish()
        .describe("The cursor from a previous page's `next` link. Opaque. Ignored without `limit`."),
    end_date: zod
        .string()
        .nullish()
        .describe(
            'End date (YYYY-MM-DD, UTC), inclusive. Defaults to yesterday if both dates are omitted, or today if only start_date is provided.'
        ),
    interval: zod.string().nullish(),
    limit: zod
        .number()
        .min(1)
        .max(billingSpendTimeseriesRetrieveQueryLimitMax)
        .nullish()
        .describe(
            'Series per page, ranked by total, with a `next` link for the page after. Requires a project breakdown and is ignored without one. Omit it to get every series at once.'
        ),
    start_date: zod
        .string()
        .nullish()
        .describe(
            'Start date (YYYY-MM-DD, UTC), or \"all\" for 2020-01-01. If both dates are omitted, defaults to 30 days ago.'
        ),
    team_ids: zod
        .string()
        .nullish()
        .describe(
            'JSON-encoded array of numeric team\/project IDs to filter on, for example [1,2]. Omit for all projects available to the caller. Full billing-access callers can read all organization projects; member read-only callers are limited to visible projects and any project scope on their token.'
        ),
    top_projects: zod
        .number()
        .min(1)
        .max(billingSpendTimeseriesRetrieveQueryTopProjectsMax)
        .nullish()
        .describe(
            "With a project breakdown, return only this many highest-usage projects and fold the rest into a single 'all other projects' series, so the totals still reconcile. Omit it to get every project."
        ),
    usage_types: zod
        .string()
        .nullish()
        .describe(
            'JSON-encoded array of usage type identifiers to filter on. Valid values: event_count_in_period, exceptions_captured_in_period, recording_count_in_period, rows_synced_in_period, free_historical_rows_synced_in_period, survey_responses_count_in_period, mobile_recording_count_in_period, mobile_billable_recording_count_in_period, billable_feature_flag_requests_count_in_period, enhanced_persons_event_count_in_period, ai_event_count_in_period, cdp_billable_invocations_in_period, rows_exported_in_period, ai_credits_used_in_period, signals_credits_used_in_period, signals_spend_credits_used_in_period, posthog_code_credits_used_in_period, posthog_code_token_credits_used_in_period, sandbox_compute_credits_used_in_period, sandbox_compute_cpu_millicore_seconds_in_period, sandbox_compute_memory_mib_seconds_in_period, workflow_emails_sent_in_period, workflow_billable_invocations_in_period, logs_and_traces_mb_in_period, logs_mb_in_period, apm_tracing_mb_in_period, logs_retention_30d_mb_in_period, logs_retention_mb_days_in_period, replay_vision_credits_used_in_period, mcp_event_count_in_period, data_pipelines, group_analytics. E.g. [\"event_count_in_period\",\"recording_count_in_period\"]. Omit for all types.'
        ),
})

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary Get the organization's subscription
 */
export const BillingSubscriptionRetrieveParams = () => zod.object({
    organization_id: zod
        .string()
        .describe(
            "ID of the organization you're trying to access. To find the ID of the organization, make a call to \/api\/organizations\/."
        ),
})

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary Get usage so far this billing period
 */
export const BillingUsageSummaryRetrieveParams = () => zod.object({
    organization_id: zod
        .string()
        .describe(
            "ID of the organization you're trying to access. To find the ID of the organization, make a call to \/api\/organizations\/."
        ),
})

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary Get usage against limits, without the counts
 */
export const BillingUsageStatusRetrieveParams = () => zod.object({
    organization_id: zod
        .string()
        .describe(
            "ID of the organization you're trying to access. To find the ID of the organization, make a call to \/api\/organizations\/."
        ),
})

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary Usage over time
 */
export const BillingUsageTimeseriesRetrieveParams = () => zod.object({
    organization_id: zod
        .string()
        .describe(
            "ID of the organization you're trying to access. To find the ID of the organization, make a call to \/api\/organizations\/."
        ),
})

export const billingUsageTimeseriesRetrieveQueryCursorMax = 512

export const billingUsageTimeseriesRetrieveQueryLimitMax = 1000

export const billingUsageTimeseriesRetrieveQueryTopProjectsMax = 200

export const BillingUsageTimeseriesRetrieveQueryParams = () => zod.object({
    breakdowns: zod
        .string()
        .nullish()
        .describe(
            'JSON-encoded array of breakdown dimensions. Omit it for one series across the whole organization. Pass `[\"type\"]` for a series per product. Pass `[\"type\",\"team\"]` for a series per product per project. To break usage down by project, pass `\"type\"` with `\"team\"`: billing counts usage per product, and the counts do not add up across products.'
        ),
    cursor: zod
        .string()
        .max(billingUsageTimeseriesRetrieveQueryCursorMax)
        .nullish()
        .describe("The cursor from a previous page's `next` link. Opaque. Ignored without `limit`."),
    end_date: zod
        .string()
        .nullish()
        .describe(
            'End date (YYYY-MM-DD, UTC), inclusive. Defaults to yesterday if both dates are omitted, or today if only start_date is provided.'
        ),
    interval: zod.string().nullish(),
    limit: zod
        .number()
        .min(1)
        .max(billingUsageTimeseriesRetrieveQueryLimitMax)
        .nullish()
        .describe(
            'Series per page, ranked by total, with a `next` link for the page after. Requires a project breakdown and is ignored without one. Omit it to get every series at once.'
        ),
    start_date: zod
        .string()
        .nullish()
        .describe(
            'Start date (YYYY-MM-DD, UTC), or \"all\" for 2020-01-01. If both dates are omitted, defaults to 30 days ago.'
        ),
    team_ids: zod
        .string()
        .nullish()
        .describe(
            'JSON-encoded array of numeric team\/project IDs to filter on, for example [1,2]. Omit for all projects available to the caller. Full billing-access callers can read all organization projects; member read-only callers are limited to visible projects and any project scope on their token.'
        ),
    top_projects: zod
        .number()
        .min(1)
        .max(billingUsageTimeseriesRetrieveQueryTopProjectsMax)
        .nullish()
        .describe(
            "With a project breakdown, return only this many highest-usage projects and fold the rest into a single 'all other projects' series, so the totals still reconcile. Omit it to get every project."
        ),
    usage_types: zod
        .string()
        .nullish()
        .describe(
            'JSON-encoded array of usage type identifiers to filter on. Valid values: event_count_in_period, exceptions_captured_in_period, recording_count_in_period, rows_synced_in_period, free_historical_rows_synced_in_period, survey_responses_count_in_period, mobile_recording_count_in_period, mobile_billable_recording_count_in_period, billable_feature_flag_requests_count_in_period, enhanced_persons_event_count_in_period, ai_event_count_in_period, cdp_billable_invocations_in_period, rows_exported_in_period, ai_credits_used_in_period, signals_credits_used_in_period, signals_spend_credits_used_in_period, posthog_code_credits_used_in_period, posthog_code_token_credits_used_in_period, sandbox_compute_credits_used_in_period, sandbox_compute_cpu_millicore_seconds_in_period, sandbox_compute_memory_mib_seconds_in_period, workflow_emails_sent_in_period, workflow_billable_invocations_in_period, logs_and_traces_mb_in_period, logs_mb_in_period, apm_tracing_mb_in_period, logs_retention_30d_mb_in_period, logs_retention_mb_days_in_period, replay_vision_credits_used_in_period, mcp_event_count_in_period, data_pipelines, group_analytics. E.g. [\"event_count_in_period\",\"recording_count_in_period\"]. Omit for all types.'
        ),
})

/**
 * Read one project's usage and its share of the organization's spend, and its organization's
 * features, products and usage status.
 *
 * A credential reaches a project when it covers the project. An organization-wide session, personal
 * key or OAuth token covers every project. A project-scoped key covers its projects, and a project
 * secret key with `billing:read` covers its own project.
 * @summary Get the features the project's organization has
 */
export const BillingProjectFeaturesRetrieveParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Read one project's usage and its share of the organization's spend, and its organization's
 * features, products and usage status.
 *
 * A credential reaches a project when it covers the project. An organization-wide session, personal
 * key or OAuth token covers every project. A project-scoped key covers its projects, and a project
 * secret key with `billing:read` covers its own project.
 * @summary Get a project's forecast for the rest of the billing period
 */
export const BillingProjectForecastRetrieveParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Read one project's usage and its share of the organization's spend, and its organization's
 * features, products and usage status.
 *
 * A credential reaches a project when it covers the project. An organization-wide session, personal
 * key or OAuth token covers every project. A project-scoped key covers its projects, and a project
 * secret key with `billing:read` covers its own project.
 * @summary Get every product in summary for the project's organization
 */
export const BillingProjectProductsSummaryRetrieveParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Read one project's usage and its share of the organization's spend, and its organization's
 * features, products and usage status.
 *
 * A credential reaches a project when it covers the project. An organization-wide session, personal
 * key or OAuth token covers every project. A project-scoped key covers its projects, and a project
 * secret key with `billing:read` covers its own project.
 * @summary Get a project's share of spend so far this billing period
 */
export const BillingProjectSpendRetrieveParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Read one project's usage and its share of the organization's spend, and its organization's
 * features, products and usage status.
 *
 * A credential reaches a project when it covers the project. An organization-wide session, personal
 * key or OAuth token covers every project. A project-scoped key covers its projects, and a project
 * secret key with `billing:read` covers its own project.
 * @summary A project's share of spend over time
 */
export const BillingProjectSpendTimeseriesRetrieveParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const BillingProjectSpendTimeseriesRetrieveQueryParams = () => zod.object({
    breakdowns: zod
        .string()
        .nullish()
        .describe(
            'JSON-encoded array of breakdown dimensions. Omit it for one series across the project. Pass `[\"type\"]` for a series per product.'
        ),
    end_date: zod
        .string()
        .nullish()
        .describe(
            'End date (YYYY-MM-DD, UTC), inclusive. Defaults to yesterday if both dates are omitted, or today if only start_date is provided.'
        ),
    interval: zod.string().nullish(),
    start_date: zod
        .string()
        .nullish()
        .describe(
            'Start date (YYYY-MM-DD, UTC), or \"all\" for 2020-01-01. If both dates are omitted, defaults to 30 days ago.'
        ),
    usage_types: zod
        .string()
        .nullish()
        .describe(
            'JSON-encoded array of usage type identifiers to filter on. Valid values: event_count_in_period, exceptions_captured_in_period, recording_count_in_period, rows_synced_in_period, free_historical_rows_synced_in_period, survey_responses_count_in_period, mobile_recording_count_in_period, mobile_billable_recording_count_in_period, billable_feature_flag_requests_count_in_period, enhanced_persons_event_count_in_period, ai_event_count_in_period, cdp_billable_invocations_in_period, rows_exported_in_period, ai_credits_used_in_period, signals_credits_used_in_period, signals_spend_credits_used_in_period, posthog_code_credits_used_in_period, posthog_code_token_credits_used_in_period, sandbox_compute_credits_used_in_period, sandbox_compute_cpu_millicore_seconds_in_period, sandbox_compute_memory_mib_seconds_in_period, workflow_emails_sent_in_period, workflow_billable_invocations_in_period, logs_and_traces_mb_in_period, logs_mb_in_period, apm_tracing_mb_in_period, logs_retention_30d_mb_in_period, logs_retention_mb_days_in_period, replay_vision_credits_used_in_period, mcp_event_count_in_period, data_pipelines, group_analytics. E.g. [\"event_count_in_period\",\"recording_count_in_period\"]. Omit for all types.'
        ),
})

/**
 * Read one project's usage and its share of the organization's spend, and its organization's
 * features, products and usage status.
 *
 * A credential reaches a project when it covers the project. An organization-wide session, personal
 * key or OAuth token covers every project. A project-scoped key covers its projects, and a project
 * secret key with `billing:read` covers its own project.
 * @summary Get a project's usage so far this billing period
 */
export const BillingProjectUsageRetrieveParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Read one project's usage and its share of the organization's spend, and its organization's
 * features, products and usage status.
 *
 * A credential reaches a project when it covers the project. An organization-wide session, personal
 * key or OAuth token covers every project. A project-scoped key covers its projects, and a project
 * secret key with `billing:read` covers its own project.
 * @summary Get whether the project's organization is over or near its limits, without the counts or limits
 */
export const BillingProjectUsageStatusRetrieveParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

/**
 * Read one project's usage and its share of the organization's spend, and its organization's
 * features, products and usage status.
 *
 * A credential reaches a project when it covers the project. An organization-wide session, personal
 * key or OAuth token covers every project. A project-scoped key covers its projects, and a project
 * secret key with `billing:read` covers its own project.
 * @summary A project's usage over time
 */
export const BillingProjectUsageTimeseriesRetrieveParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const BillingProjectUsageTimeseriesRetrieveQueryParams = () => zod.object({
    breakdowns: zod
        .string()
        .nullish()
        .describe(
            'JSON-encoded array of breakdown dimensions. Omit it for one series across the project. Pass `[\"type\"]` for a series per product.'
        ),
    end_date: zod
        .string()
        .nullish()
        .describe(
            'End date (YYYY-MM-DD, UTC), inclusive. Defaults to yesterday if both dates are omitted, or today if only start_date is provided.'
        ),
    interval: zod.string().nullish(),
    start_date: zod
        .string()
        .nullish()
        .describe(
            'Start date (YYYY-MM-DD, UTC), or \"all\" for 2020-01-01. If both dates are omitted, defaults to 30 days ago.'
        ),
    usage_types: zod
        .string()
        .nullish()
        .describe(
            'JSON-encoded array of usage type identifiers to filter on. Valid values: event_count_in_period, exceptions_captured_in_period, recording_count_in_period, rows_synced_in_period, free_historical_rows_synced_in_period, survey_responses_count_in_period, mobile_recording_count_in_period, mobile_billable_recording_count_in_period, billable_feature_flag_requests_count_in_period, enhanced_persons_event_count_in_period, ai_event_count_in_period, cdp_billable_invocations_in_period, rows_exported_in_period, ai_credits_used_in_period, signals_credits_used_in_period, signals_spend_credits_used_in_period, posthog_code_credits_used_in_period, posthog_code_token_credits_used_in_period, sandbox_compute_credits_used_in_period, sandbox_compute_cpu_millicore_seconds_in_period, sandbox_compute_memory_mib_seconds_in_period, workflow_emails_sent_in_period, workflow_billable_invocations_in_period, logs_and_traces_mb_in_period, logs_mb_in_period, apm_tracing_mb_in_period, logs_retention_30d_mb_in_period, logs_retention_mb_days_in_period, replay_vision_credits_used_in_period, mcp_event_count_in_period, data_pipelines, group_analytics. E.g. [\"event_count_in_period\",\"recording_count_in_period\"]. Omit for all types.'
        ),
})
