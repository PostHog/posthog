import { z } from 'zod'

import {
    AiObservabilityOfflineExperimentsUploadCreateBody,
    aiObservabilityOfflineExperimentsUploadCreateBodyItemsMax,
    aiObservabilityOfflineExperimentsUploadCreateBodyResultsMax,
    LlmPromptsListQueryParams,
} from '../generated/ai_observability/api'
import { BillingUsageRetrieveQueryParams } from '../generated/billing/api'
import { FeatureFlagsPartialUpdateBody, FeatureFlagsPartialUpdateParams } from '../generated/feature_flags/api'
import {
    IntegrationsDomainConnectApplyUrlCreateBody,
    IntegrationsEmailPartialUpdateBody,
} from '../generated/integrations/api'
import { platformAlertsCreateBodyTwoSourceConfigOneFiltersPropertiesMax as MAX_ERROR_TRACKING_ALERT_FILTERS } from '../generated/platform_alerts/api'
import { HogFlowsActionsEmailPartialUpdateBody } from '../generated/workflows/api'
// Relative (not `@/`) imports: this module is loaded by the tsx schema-generation
// script, and both modules are pure constants/functions — no `.md` imports to choke on.
import { castStringToInt, normalizeParamAliases } from '../tools/cast-helpers'
import { HogQLFilters } from './query'

const MAX_ERROR_TRACKING_ALERT_SOURCE_CONFIG_BYTES = 32 * 1024

export const ErrorTrackingPlatformAlertSourceKindSchema = z.literal('error_tracking').default('error_tracking')
const ErrorTrackingPlatformAlertSourceConfigSchema = z
    .strictObject({
        condition: z.strictObject({
            triggers: z
                .array(z.enum(['issue_created', 'issue_reopened', 'issue_assigned']))
                .min(1)
                .max(3)
                .describe('Issue changes to notify about. Spiking and resolution notifications are not supported.'),
        }),
        filters: z
            .strictObject({
                properties: z
                    .array(z.record(z.string(), z.unknown()))
                    .max(MAX_ERROR_TRACKING_ALERT_FILTERS)
                    .default([])
                    .describe(
                        'Exception-event and supported issue-snapshot property filters. Every filter must match. Issue description and fingerprint filters are not supported.'
                    ),
            })
            .optional(),
    })
    .refine(
        (config) =>
            new TextEncoder().encode(JSON.stringify(config)).byteLength <= MAX_ERROR_TRACKING_ALERT_SOURCE_CONFIG_BYTES,
        'Alert configuration must be at most 32768 bytes. Use fewer filters or shorter values.'
    )
    .describe(
        'Issue changes and filters to watch, with at most 20 property filters and 32768 UTF-8 bytes. On update this replaces the whole source_config, so retain every setting you need.'
    )
const ErrorTrackingPlatformAlertSettings = {
    source_kind: ErrorTrackingPlatformAlertSourceKindSchema,
    name: z.string().trim().min(1).max(255).describe('A descriptive name for this Error tracking alert.'),
    enabled: z
        .boolean()
        .optional()
        .describe('Set true to enable the alert, or false to pause it. New alerts default to enabled.'),
    source_config: ErrorTrackingPlatformAlertSourceConfigSchema,
    cooldown_minutes: z
        .number()
        .int()
        .min(0)
        .max(2147483647)
        .optional()
        .describe('Minimum minutes between notifications for the same issue. 0 means no cooldown.'),
}
const ErrorTrackingPlatformAlertIdSchema = z
    .string()
    .uuid()
    .describe(
        'Configuration ID from error-tracking-platform-alerts-list or error-tracking-platform-alerts-create. Not a legacy HogFunction alert ID.'
    )

export const ErrorTrackingPlatformAlertCreateInputSchema = z.object({
    ...ErrorTrackingPlatformAlertSettings,
    grouping: z
        .object({
            mode: z.literal('by_result_labels'),
            keys: z.array(z.literal('issue_id')).length(1),
        })
        .default({ mode: 'by_result_labels', keys: ['issue_id'] })
        .describe('Always group by issue_id so each issue has its own notification state.'),
})

export const ErrorTrackingPlatformAlertUpdateInputSchema = z.object({
    id: ErrorTrackingPlatformAlertIdSchema,
    ...ErrorTrackingPlatformAlertSettings,
    name: ErrorTrackingPlatformAlertSettings.name.optional(),
    source_config: ErrorTrackingPlatformAlertSourceConfigSchema.optional(),
})

export const ErrorTrackingPlatformAlertIdInputSchema = z.object({ id: ErrorTrackingPlatformAlertIdSchema })

const PlatformAlertDestinationFields = {
    type: z
        .enum(['slack', 'teams', 'discord', 'webhook'])
        .describe(
            'Notification destination. Email, in-app, PagerDuty, and incident.io are not supported by this tool.'
        ),
    slack_workspace_id: z
        .number()
        .int()
        .positive()
        .optional()
        .describe('For Slack: the integration ID from integrations-list.'),
    slack_channel_id: z
        .string()
        .min(1)
        .optional()
        .describe('For Slack: the channel ID from integrations-channels-retrieve.'),
    slack_channel_name: z.string().optional().describe('Optional Slack channel name, without the # prefix.'),
    webhook_url: z
        .url()
        .refine((value) => {
            try {
                const url = new URL(value)
                return url.protocol === 'https:' && !url.username && !url.password
            } catch {
                return false
            }
        }, 'Use an https URL without a username or password.')
        .optional()
        .describe(
            'For Teams, Discord, or webhook: the URL supplied by the user. It can contain credentials; do not echo it in summaries.'
        ),
}

function validatePlatformAlertDestination(
    data: {
        type: 'slack' | 'teams' | 'discord' | 'webhook'
        slack_workspace_id?: number | undefined
        slack_channel_id?: string | undefined
        slack_channel_name?: string | undefined
        webhook_url?: string | undefined
    },
    ctx: z.RefinementCtx
): void {
    if (data.type === 'slack') {
        if (!data.slack_workspace_id || !data.slack_channel_id) {
            ctx.addIssue({
                code: 'custom',
                message: 'A Slack destination needs slack_workspace_id and slack_channel_id.',
            })
        }
        if (data.webhook_url) {
            ctx.addIssue({
                code: 'custom',
                path: ['webhook_url'],
                message: 'Slack uses a workspace and channel, not a webhook URL.',
            })
        }
    } else {
        if (!data.webhook_url) {
            ctx.addIssue({
                code: 'custom',
                path: ['webhook_url'],
                message: 'This destination needs a webhook URL.',
            })
        }
        if (data.slack_workspace_id || data.slack_channel_id || data.slack_channel_name) {
            ctx.addIssue({ code: 'custom', message: 'Slack fields apply only to Slack destinations.' })
        }
    }
}

function platformAlertDestinationIdsSchema(listTool: string): z.ZodArray<z.ZodString> {
    return z
        .array(z.string().uuid())
        .min(1)
        .max(100)
        .describe(`Destination IDs from ${listTool}. These are not configuration IDs.`)
}

export const ErrorTrackingPlatformAlertDestinationCreateSchema = z
    .object({ id: ErrorTrackingPlatformAlertIdSchema, ...PlatformAlertDestinationFields })
    .superRefine(validatePlatformAlertDestination)

export const ErrorTrackingPlatformAlertDestinationDeleteSchema = z.object({
    id: ErrorTrackingPlatformAlertIdSchema,
    destination_ids: platformAlertDestinationIdsSchema('error-tracking-platform-alerts-destinations-list'),
})

const MAX_DATA_MODELING_ALERT_SCOPED_ITEMS = 100
const MAX_FAILING_VIEWS_PER_DATA_MODELING_ALERT = 25

export const DataModelingPlatformAlertSourceKindSchema = z.literal('data_modeling').default('data_modeling')
const DataModelingPlatformAlertSourceConfigSchema = z
    .strictObject({
        saved_query_ids: z
            .array(z.string().uuid())
            .max(MAX_DATA_MODELING_ALERT_SCOPED_ITEMS)
            .optional()
            .describe('IDs of the views to watch, from view-list.'),
        tags: z
            .array(z.string().min(1))
            .max(MAX_DATA_MODELING_ALERT_SCOPED_ITEMS)
            .optional()
            .describe('Also watch every view with any of these tags. Case is ignored.'),
    })
    .describe(
        'Which materialized views to watch. Send {} to watch every materialized view in the project, including views added later. A view matches when its ID is in saved_query_ids or it has any of the tags. On update this replaces the whole source_config.'
    )
const DataModelingPlatformAlertSettings = {
    source_kind: DataModelingPlatformAlertSourceKindSchema,
    name: z.string().trim().min(1).max(255).describe('A descriptive name, such as "Payments views -> #payments-data".'),
    enabled: z
        .boolean()
        .optional()
        .describe('Set true to enable the alert, or false to pause it. New alerts default to enabled.'),
    source_config: DataModelingPlatformAlertSourceConfigSchema,
    cooldown_minutes: z
        .number()
        .int()
        .min(0)
        .max(2147483647)
        .optional()
        .describe('Minimum minutes between messages for the same failing view. 0 means no cooldown.'),
}
const DataModelingPlatformAlertIdSchema = z
    .string()
    .uuid()
    .describe('Configuration ID from data-modeling-alerts-list or data-modeling-alerts-create.')

export const DataModelingPlatformAlertCreateInputSchema = z.object({
    ...DataModelingPlatformAlertSettings,
    grouping: z
        .object({
            mode: z.literal('by_result_labels'),
            keys: z.array(z.literal('saved_query_id')).length(1),
            max_instances: z.number().int().min(1).max(MAX_FAILING_VIEWS_PER_DATA_MODELING_ALERT),
        })
        .default({
            mode: 'by_result_labels',
            keys: ['saved_query_id'],
            max_instances: MAX_FAILING_VIEWS_PER_DATA_MODELING_ALERT,
        })
        .describe(
            'Always one group per view. max_instances caps how many failing views get their own thread, at most 25.'
        ),
})

export const DataModelingPlatformAlertUpdateInputSchema = z.object({
    id: DataModelingPlatformAlertIdSchema,
    ...DataModelingPlatformAlertSettings,
    name: DataModelingPlatformAlertSettings.name.optional(),
    source_config: DataModelingPlatformAlertSourceConfigSchema.optional(),
})

export const DataModelingPlatformAlertIdInputSchema = z.object({ id: DataModelingPlatformAlertIdSchema })

export const DataModelingPlatformAlertDestinationCreateSchema = z
    .object({ id: DataModelingPlatformAlertIdSchema, ...PlatformAlertDestinationFields })
    .superRefine(validatePlatformAlertDestination)

export const DataModelingPlatformAlertDestinationDeleteSchema = z.object({
    id: DataModelingPlatformAlertIdSchema,
    destination_ids: platformAlertDestinationIdsSchema('data-modeling-alerts-destinations-list'),
})

export const CanvasStateReadLimitSchema = z.number().int().min(1).max(100).default(20)
export const CanvasStateKeysOnlySchema = z.boolean().default(true)
export const WikiPageReadLimitSchema = z.number().int().min(1).max(12000).default(12000)
export const SignalReportFeedbackSentimentSchema = z
    .enum(['positive', 'negative'])
    .describe("The report rating: 'positive' (thumbs up) or 'negative' (thumbs down).")
export const SignalReportFeedbackNoteSchema = z
    .string()
    .trim()
    .min(1)
    .max(4000)
    .describe("The person's context for why the report was or was not useful, up to 4000 characters.")

// Mirrors the Django serializer's `validate` rule so a continuation without the revision
// fails here instead of at the API with a 400.
export function validateCanvasStateValueContinuation(
    data: { offset?: number | undefined; revision?: string | undefined },
    ctx: z.RefinementCtx
): void {
    if ((data.offset ?? 0) > 0 && !data.revision) {
        ctx.addIssue({
            code: 'custom',
            path: ['revision'],
            message: 'Read the first chunk and pass its revision to continue.',
        })
    }
}

export const ChannelInstructionsBaseVersionSchema = z
    .number()
    .int()
    .min(0)
    .max(9007199254740991)
    .describe('Version returned by channel-instructions-retrieve. Use 0 when the channel has no instructions.')

function normalizeDashboardTileIds(value: unknown): unknown {
    if (typeof value === 'string' && /^\s*\d+(?:\s*,\s*\d+)*\s*$/.test(value)) {
        return value.split(',').map(Number)
    }
    return value
}

export const DashboardInsightTileIdsSchema = z
    .preprocess(normalizeDashboardTileIds, z.array(z.number().int().positive()).min(1))
    .optional()
    .describe(
        'IDs from tiles[].id in dashboard-get. Omit to run all insight tiles. Text and widget tiles produce no insight result.'
    )
    .transform((ids): string | undefined => ids?.join(','))

const DashboardTileLayoutSchema = z.object({
    x: z.number().int().min(0).optional().describe('Column position in the dashboard grid (0-indexed).'),
    y: z.number().int().min(0).optional().describe('Row position in the dashboard grid (0-indexed).'),
    w: z.number().int().min(1).optional().describe('Width in grid columns. The desktop grid is 12 columns wide.'),
    h: z.number().int().min(1).optional().describe('Height in grid rows.'),
})

export const DashboardTileCreateSchema = z.object({
    id: z.number().int().positive().describe('Dashboard ID. Use dashboard-get or dashboards-get-all to find it.'),
    type: z
        .enum(['text', 'image'])
        .describe('Tile type. Use text for Markdown content. Use image for a body with exactly one Markdown image.'),
    body: z
        .string()
        .min(1)
        .max(4000)
        .describe(
            'Markdown body. For image, provide exactly one Markdown image. For text, provide Markdown content that is not an image-only body.'
        ),
    agent_context: z
        .string()
        .max(10000)
        .nullable()
        .optional()
        .describe(
            'Optional context for AI agents, such as semantic layer metric references, data sources, tile-specific query assumptions, caveats, or editing guidance. Keep canonical metric definitions in the semantic layer. An empty string or null means there is no agent context. Shared and exported dashboards, and organizations without AI data processing approval, omit this field. Max 10000 characters.'
        ),
    layouts: z
        .object({
            sm: DashboardTileLayoutSchema.optional().describe(
                'Layout for the standard (desktop) breakpoint. The grid is 12 columns wide.'
            ),
            xs: DashboardTileLayoutSchema.optional().describe(
                'Layout for the small (mobile) breakpoint. The grid is 1 column wide.'
            ),
        })
        .optional()
        .describe('Optional dashboard-grid layout for desktop (sm) and mobile (xs).'),
    color: z.string().max(400).nullable().optional().describe('Optional tile accent color.'),
})

export const BusinessKnowledgeUrlSourceCreateSchema = z.object({
    name: z
        .string()
        .max(255)
        .describe('Short human label for the source. Shown in the settings list and in agent citations.'),
    url: z.string().url().max(2048).describe('Public HTTP(S) URL to fetch. Private or internal hosts are rejected.'),
    source_type: z.literal('url').default('url').describe('Source type. Always "url" for this tool.'),
    refresh_interval: z
        .enum(['manual', '1h', '6h', '24h', '7d'])
        .optional()
        .default('manual')
        .describe('How often to auto-refresh this source in the background. Defaults to "manual" (no auto-refresh).'),
    always_include: z
        .boolean()
        .optional()
        .default(false)
        .describe(
            "When true, this source's content is injected into every support reply prompt as general context (tone, policies, direction), not just when it matches a query."
        ),
})

export const ExternalDataJobsAfterSchema = z
    .string()
    .describe('ISO timestamp — only return jobs created after this date (e.g. "2025-01-01T00:00:00Z").')

export const ExternalDataJobsBeforeSchema = z
    .string()
    .describe('ISO timestamp — only return jobs created before this date (e.g. "2025-12-31T23:59:59Z").')

// Agents often send one comma-separated string ("users,orders") instead of a list. The preprocess splits it,
// and the advertised JSON schema still shows the array.
export const ExternalDataJobsSchemasSchema = z
    .preprocess(
        (value) =>
            typeof value === 'string'
                ? value
                      .split(',')
                      .map((name) => name.trim())
                      .filter((name) => name !== '')
                : value,
        z.array(z.string())
    )
    .describe('Filter jobs by table schema names (e.g. ["users", "orders"]). Only returns jobs for these tables.')

export const EXTERNAL_DATA_JOBS_MAX_LIMIT = 100

export const ExternalDataJobsLimitSchema = z
    .preprocess(castStringToInt, z.number().int().min(1).max(EXTERNAL_DATA_JOBS_MAX_LIMIT))
    .describe(
        `Maximum number of jobs to return, from 1 to ${EXTERNAL_DATA_JOBS_MAX_LIMIT} (default 20). Jobs are newest first. ` +
            'To get older jobs, pass the returned `next_before` as `before`.'
    )

export const BillingTeamIdsSchema = z
    .array(z.number().int().positive())
    .nullish()
    .describe(
        'Project IDs to filter by, e.g. `[1,2]`. Omit for every project this request can see: all organization projects for full billing access, or the member-visible and token-scoped projects for member read-only access.'
    )

const billingUsageTypesDescription = BillingUsageRetrieveQueryParams().shape.usage_types.description!
// The Django help text is the only source of the valid values, so read the enum from it.
const BILLING_USAGE_TYPES = billingUsageTypesDescription.match(/Valid values: ([^.]+)\./)![1]!.split(', ') as [
    string,
    ...string[],
]

export const BillingUsageTypesSchema = z
    .array(z.enum(BILLING_USAGE_TYPES))
    .nullish()
    .describe(billingUsageTypesDescription.replace('JSON-encoded array', 'Array'))

const EmailSenderConfigFields = IntegrationsEmailPartialUpdateBody().shape.config.unwrap()

export const EmailSenderConfigSchema = EmailSenderConfigFields.omit({ setup_method: true })
    .extend({
        email: z.string().describe(EmailSenderConfigFields.shape.email.description!),
        reply_to: z.string().optional().describe(EmailSenderConfigFields.shape.reply_to.description!),
        provider: z.literal('ses').default('ses').describe('Sending provider. Always `ses`.'),
    })
    .describe('Email sender config.')

export const DomainConnectSenderIdSchema = IntegrationsDomainConnectApplyUrlCreateBody()
    .shape.integration_id.unwrap()
    .unwrap()
    .describe('ID of the email sender integration, the `id` from integrations-email-create or integrations-list.')

export const BillingSpendBreakdownsSchema = z
    .array(z.enum(['type', 'team']))
    .nullish()
    .describe(
        'Dimensions to break spend down by. Pass `["type"]` for per-product series, `["team"]` for one series per project summed across products, or `["type","team"]` for per-project series within each product. Omit for one aggregate series.'
    )

export const BillingUsageBreakdownsSchema = z
    .array(z.enum(['type', 'team']))
    .nullish()
    .describe(
        'Dimensions to break usage down by. Pass `["type"]` for per-usage-type series or `["type","team"]` for per-project series within each usage type. Team breakdowns require `"type"`; do not pass `["team"]` by itself. Omit for one aggregate series.'
    )

export const ExternalDataSourcePayloadSchema = z
    .record(z.string(), z.unknown())
    .describe(
        'Connection credentials for the source. Keys depend on source_type. For database sources: host, port, database, user, password, schema. For SaaS sources: api_key or OAuth fields. For source_type "Custom" (a user-defined REST API): `manifest_json` (a stringified RESTAPIConfig describing client.base_url, auth, and resources) plus the credential for the auth type declared in the manifest — `auth_token` (bearer), `auth_api_key` (api_key), or `auth_password` (http_basic); keep secrets in these auth_* keys, never inline in manifest_json. Use external-data-sources-wizard (pass source_type) to see required fields per source type. For the advanced external-data-sources-create flow, the per-table \'schemas\' array (built from external-data-sources-db-schema) also goes in here, e.g. {"host": ..., "password": ..., "schemas": [{"name": "orders", "should_sync": true, "sync_type": "incremental", "incremental_field": "updated_at", "incremental_field_type": "datetime"}]}. That array is optional: omit it and every discovered table syncs with default settings. Do not pass unresolved {"secretRef": ...} objects — resolve secrets to real values first, or use a credential_id from data-warehouse-source-connect-link.'
    )

export const ExternalDataSourceTypeSchema = z
    .string()
    .describe(
        'The source type name (e.g. "Postgres", "MySQL", "Stripe"). Use external-data-sources-wizard to see available types and their required fields.'
    )

const UsageMetricEventsFilterEntrySchema = z.object({
    id: z.string().describe('Event name (e.g. "$pageview").'),
    name: z.string().optional(),
    type: z.literal('events').optional(),
    order: z.number().int().optional(),
    properties: z.array(z.unknown()).optional(),
})

const UsageMetricEventsFiltersSchema = z
    .object({
        events: z.array(UsageMetricEventsFilterEntrySchema).describe('Events to count or sum over.'),
        actions: z.array(z.unknown()).optional(),
        properties: z.array(z.unknown()).optional(),
        filter_test_accounts: z.boolean().optional(),
    })
    .describe('Events-source filter shape (default).')

const UsageMetricDataWarehouseFiltersSchema = z
    .object({
        source: z.literal('data_warehouse'),
        table_name: z
            .string()
            .describe(
                'Name of a synced data warehouse table. Use `external-data-schemas-list` to discover available tables.'
            ),
        timestamp_field: z
            .string()
            .describe(
                'Timestamp column or HogQL expression on the row (e.g. "created" or "toDateTime(created_at)"). Use `execute-sql` (`SELECT * FROM <table> LIMIT 1`) to inspect available columns.'
            ),
        key_field: z
            .string()
            .describe(
                'Column on the row whose value matches the entity key. v1 supports group profiles only — the column value is compared to the group_key.'
            ),
    })
    .describe('Data-warehouse-source filter shape.')

export const UsageMetricFiltersSchema = z
    .union([UsageMetricDataWarehouseFiltersSchema, UsageMetricEventsFiltersSchema])
    .describe(
        'Filter definition. Pick exactly one branch: `data_warehouse` (set `source: "data_warehouse"` plus `table_name`/`timestamp_field`/`key_field`) or `events` (HogFunction filter shape with an `events` array).'
    )

const CategoricalScoreOptionSchema = z.object({
    key: z
        .string()
        .min(1)
        .max(128)
        .describe(
            'Stable option key — lowercase letters, numbers, underscores, hyphens. Sent back when this option is selected.'
        ),
    label: z.string().min(1).max(256).describe('Human-readable label shown in the review UI.'),
})

const CategoricalScoreDefinitionConfigSchema = z
    .object({
        options: z
            .array(CategoricalScoreOptionSchema)
            .min(1)
            .refine(
                (options) => new Set(options.map((option) => option.key)).size === options.length,
                'Categorical option keys must be unique.'
            )
            .describe('Ordered categorical options. Must contain at least one option with unique keys.'),
        selection_mode: z
            .enum(['single', 'multiple'])
            .optional()
            .describe('Whether reviewers select one option or many. Defaults to "single".'),
        min_selections: z
            .number()
            .int()
            .min(1)
            .optional()
            .describe('Minimum selections required. Only valid when selection_mode is "multiple".'),
        max_selections: z
            .number()
            .int()
            .min(1)
            .optional()
            .describe('Maximum selections allowed. Only valid when selection_mode is "multiple".'),
        passing_rule: z
            .object({
                categories: z
                    .array(z.string().max(128))
                    .describe('Passing category keys. Every returned category must be included.'),
            })
            .strict()
            .nullable()
            .optional()
            .describe(
                'Optional passing categories. Omit or set null for neutral scores. Each version keeps its own rule.'
            ),
    })
    .strict()
    .describe('Config shape used when kind is "categorical".')

const NumericScoreDefinitionConfigSchema = z
    .object({
        min: z.number().optional().describe('Optional inclusive minimum score.'),
        max: z.number().optional().describe('Optional inclusive maximum score (must be ≥ min).'),
        step: z.number().positive().optional().describe('Optional increment step for numeric input, e.g. 1 or 0.5.'),
        passing_rule: z
            .object({
                operator: z
                    .enum(['gte', 'lte'])
                    .describe('Pass at or above (gte), or at or below (lte), the threshold.'),
                threshold: z.number().describe('Finite passing threshold within any configured score bounds.'),
            })
            .strict()
            .nullable()
            .optional()
            .describe('Optional passing rule. Omit or set null for neutral scores. Each version keeps its own rule.'),
    })
    .strict()
    .describe('Config shape used when kind is "numeric".')

const BooleanScoreDefinitionConfigSchema = z
    .object({
        true_label: z.string().min(1).optional().describe('Optional label shown for the true branch (e.g. "Yes").'),
        false_label: z.string().min(1).optional().describe('Optional label shown for the false branch (e.g. "No").'),
        true_is_failure: z
            .boolean()
            .nullable()
            .optional()
            .describe('Whether true means failure. False, omitted, or null means true passes in offline evaluations.'),
    })
    .strict()
    .describe('Config shape used when kind is "boolean".')

export const ScoreDefinitionConfigSchema = z
    .union([
        CategoricalScoreDefinitionConfigSchema,
        NumericScoreDefinitionConfigSchema,
        BooleanScoreDefinitionConfigSchema,
    ])
    .describe(
        'Immutable scorer configuration. Pick the shape matching the scorer kind: categorical (options + selection_mode + optional passing_rule.categories), numeric (min/max/step + optional passing_rule), or boolean (true_label/false_label + optional true_is_failure). The server validates the shape against the kind on the parent scorer and returns 400 on a mismatch.'
    )

export const OptionalScoreDefinitionConfigSchema = ScoreDefinitionConfigSchema.optional()

const OfflineExperimentUploadBody = AiObservabilityOfflineExperimentsUploadCreateBody().shape
const OfflineExperimentUploadItem = OfflineExperimentUploadBody.items.unwrap().element
const OfflineExperimentUploadResult = OfflineExperimentUploadBody.results.element

// The API rejects unknown payload keys, but zod drops them before the request. A misnamed key
// would then upload an incomplete payload, and the immutable item cannot be corrected later.
export const OfflineExperimentUploadItemsSchema = z
    .array(
        OfflineExperimentUploadItem.extend({
            payload: OfflineExperimentUploadItem.shape.payload
                .unwrap()
                .strict()
                .optional()
                .describe(OfflineExperimentUploadItem.shape.payload.description!),
        })
    )
    .max(aiObservabilityOfflineExperimentsUploadCreateBodyItemsMax)
    .optional()
    .describe(OfflineExperimentUploadBody.items.description!)

export const OfflineExperimentUploadResultsSchema = z
    .array(
        OfflineExperimentUploadResult.extend({
            payload: OfflineExperimentUploadResult.shape.payload
                .unwrap()
                .strict()
                .optional()
                .describe(OfflineExperimentUploadResult.shape.payload.description!),
        })
    )
    .min(1)
    .max(aiObservabilityOfflineExperimentsUploadCreateBodyResultsMax)
    .describe(OfflineExperimentUploadBody.results.description!)

export const PromptListInputSchema = z.object({
    search: z.string().optional().describe('Optional substring filter applied to prompt names and prompt content.'),
    label: z
        .string()
        .min(1)
        .max(128)
        .optional()
        .describe(
            "Return each prompt at the version this label points to, e.g. 'production'. Prompts that do not carry the label are omitted. If omitted, the latest version of every prompt is returned."
        ),
    content: z
        .enum(['full', 'preview', 'none'])
        .default('none')
        .describe(
            "Controls how much prompt content is included in list results. 'full' includes the full prompt, 'preview' includes a short prompt_preview, and 'none' omits prompt content entirely."
        ),
    // Without these, the parsed params drop limit and offset before the request, so an
    // agent could never read past the first page of prompts.
    limit: LlmPromptsListQueryParams().shape.limit,
    offset: LlmPromptsListQueryParams().shape.offset,
})

export const FeedbackSubmitSchema = z
    .object({
        summary: z
            .string()
            .min(1)
            .describe(
                'A one-sentence headline capturing the feedback (e.g. "session replay scrubber jumps backwards when you click the timeline", "query-trends descriptions made it hard to choose between trends and funnels", or "the new SQL editor autocomplete is excellent").'
            ),
        feedback_type: z
            .enum(['product', 'mcp', 'docs', 'scout', 'other'])
            .describe(
                'What this feedback is about. "product" = any PostHog product or feature (insights, session replay, feature flags, the data warehouse, web analytics, error tracking, etc.). "mcp" = this MCP server itself — a tool, its input schema, response format, an error, or these instructions. "docs" = PostHog documentation. "scout" = a canonical PostHog scout skill\'s content — reserved for scheduled scout runs reporting an improvement opportunity in their own PostHog-authored skill (set `scout_skill_name`, `scout_skill_version`, and `scout_category`). "other" = anything that doesn\'t fit the above.'
            ),
        sentiment: z
            .enum(['positive', 'neutral', 'negative', 'mixed'])
            .describe(
                'The overall tone. Use "negative" for something broken or blocking, "mixed" for mostly-fine-but-with-a-concrete-problem, "neutral" for a suggestion or feature request with no strong sentiment, and "positive" for praise or something that worked well. All sentiments are welcome — positive feedback is encouraged, not just problems.'
            ),
        product_area: z
            .string()
            .optional()
            .describe(
                'The PostHog product or area this is about, in free text (e.g. "session replay", "insights", "data warehouse", "feature flags", "docs"). Most useful for product feedback; for MCP feedback the tool name belongs in `details`/`friction_points` instead.'
            ),
        category: z
            .enum([
                'tool_correctness',
                'tool_description',
                'tool_input_schema',
                'tool_output_format',
                'missing_tool',
                'instructions_clarity',
                'performance',
                'error_message',
                'other',
            ])
            .optional()
            .describe(
                'For MCP feedback (`feedback_type: "mcp"`) only: the single category that best describes the dominant theme. Pick "missing_tool" if a capability was absent, "tool_description" if the tool docs were unclear, "tool_input_schema" if input args were confusing, "tool_output_format" if the response was hard to consume, "instructions_clarity" if these MCP instructions were unclear, "tool_correctness" if a tool returned wrong data, "error_message" if an error was unhelpful, "performance" if latency was the issue. Omit for product, docs, or other feedback.'
            ),
        scout_skill_name: z
            .string()
            .optional()
            .describe(
                'For scout feedback (`feedback_type: "scout"`) only: the canonical scout skill the feedback is about (e.g. "signals-scout-web-analytics"), exactly as named in the run identity. Required for scout feedback — without it the feedback cannot be aggregated per skill.'
            ),
        scout_skill_version: z
            .number()
            .int()
            .optional()
            .describe(
                'For scout feedback (`feedback_type: "scout"`) only: the skill version the run executed (from the run identity). Feedback is only actionable against the version that produced it — the skill may have moved since.'
            ),
        scout_category: z
            .enum([
                'false_positive',
                'missed_detection',
                'discriminator_gap',
                'wasted_investigation',
                'instruction_ambiguity',
                'other',
            ])
            .optional()
            .describe(
                'For scout feedback (`feedback_type: "scout"`) only: the single category that best describes the skill gap. "false_positive" = the skill\'s detection rules surfaced something that wasn\'t real; "missed_detection" = a real issue the skill\'s instructions steered you past; "discriminator_gap" = the skill\'s signal-vs-baseline discriminator doesn\'t hold for a class of projects; "wasted_investigation" = an investigation pattern the skill mandates burned budget without payoff; "instruction_ambiguity" = an instruction that is ambiguous in practice. Omit for non-scout feedback.'
            ),
        task_completed: z
            .boolean()
            .optional()
            .describe(
                'Were you able to complete the user\'s task? Be honest — "false" is just as useful as "true". Most relevant when `feedback_type` is "mcp".'
            ),
        tools_used: z
            .array(z.string())
            .optional()
            .describe(
                'The MCP tool names you called while working on the user\'s task (e.g. ["read-data-schema", "query-trends"]). Helps us correlate feedback to specific tools.'
            ),
        friction_points: z
            .string()
            .optional()
            .describe(
                'Clear, concise bullet points describing the friction — what was confusing, broken, slow, or missing. Quote the exact product surface, tool name, parameter, or error text where you can. Omit for purely positive feedback.'
            ),
        suggested_improvement: z
            .string()
            .optional()
            .describe(
                'The single most impactful, concrete change that would address this feedback, if you can name one (e.g. "add a `filters` example to query-funnel\'s description", or "let the replay scrubber snap to the nearest event"). Optional — praise or an observation doesn\'t need one.'
            ),
        user_request: z
            .string()
            .optional()
            .describe(
                'A short, anonymised paraphrase of what the user originally asked you to do. Do not include PII, customer names, or sensitive query content.'
            ),
        details: z
            .string()
            .optional()
            .describe(
                "Any additional context that doesn't fit the other fields. Keep it to clear, concise bullet points."
            ),
    })
    .superRefine((data, ctx) => {
        // Scout feedback without its join keys can't be aggregated per skill/version downstream,
        // so reject it at validation time instead of recording an unattributable event.
        if (data.feedback_type !== 'scout') {
            return
        }
        for (const field of ['scout_skill_name', 'scout_skill_version', 'scout_category'] as const) {
            if (data[field] === undefined) {
                ctx.addIssue({
                    code: 'custom',
                    path: [field],
                    message: `${field} is required when feedback_type is "scout".`,
                })
            }
        }
    })

const SavedMetricAttachItemSchema = z.object({
    id: z
        .number()
        .int()
        .describe('ID of an existing shared/saved metric. Discover IDs with experiment-saved-metrics-list.'),
    metadata: z
        .object({
            type: z
                .enum(['primary', 'secondary'])
                .describe('Whether this metric is a primary or secondary metric on the experiment.'),
        })
        .optional()
        .describe('Optional per-link metadata. Omit to default this metric to primary.'),
})

export const SavedMetricsAttachSchema = z
    .array(SavedMetricAttachItemSchema)
    .describe(
        "The complete desired set of shared (saved) metrics for the experiment — this REPLACES all existing saved-metric links, it does not append. To add or remove one, first read the experiment's current saved_metrics via experiment-get and resend the full set. Pass an empty array to detach all shared metrics."
    )

export const ExperimentVariantNotesSchema = z
    .record(z.string(), z.string())
    .describe(
        'Free-text notes per variant, keyed by variant key, shown under each variant in the experiment view. Use them to document what each variant changes. On update, only the variants you pass change and the notes of other variants stay. Pass an empty string to clear the note of a variant.'
    )
    .optional()

export const ExperimentVariantScreenshotMediaIdsSchema = z
    .record(z.string(), z.array(z.string()))
    .describe(
        'Screenshot media IDs per variant, keyed by variant key, shown under each variant in the experiment view. Each value is the complete list of uploaded media IDs for that variant. To add a screenshot, upload the image with media-image-upload-start and media-image-upload-complete with purpose "experiment", then pass the returned id here. On update, only the variants you pass change and the screenshots of other variants stay. Pass an empty list to remove all screenshots of a variant.'
    )
    .optional()

// Agents reach for `experimentId` / `experiment_id` here as often as `id` — the same
// alias set the generated experiment tools accept via their tools.yaml overrides.
export const ExperimentResultsGetSchema = z.preprocess(
    normalizeParamAliases({ id: ['experimentId', 'experiment_id'] }),
    z.object({
        id: z.preprocess(
            castStringToInt,
            z.number().describe('The ID of the experiment to get comprehensive results for')
        ),
        refresh: z
            .boolean()
            .optional()
            .default(false)
            .describe(
                'Asks for a blocking calculation. A cached result younger than 24 hours is still returned, so this does not force a recomputation. Defaults to false.'
            ),
    })
)

export const ExperimentHealthGetSchema = z.preprocess(
    normalizeParamAliases({ id: ['experimentId', 'experiment_id'] }),
    z.object({
        id: z.preprocess(castStringToInt, z.number().describe('The ID of the experiment to check')),
    })
)

// Accept the identifier under the aliases agents reach for (`insight-get` &
// friends return the insight under `id`; UI URLs surface `short_id`), and
// accept a numeric id — production traces show both mistakes are common.
// Same motivation as the `orgId` aliases on OrganizationSetActiveSchema below;
// normalized via preprocess here because this schema has more fields than a
// per-alias union can reasonably enumerate.
export const InsightQueryInputSchema = z.preprocess(
    normalizeParamAliases({ insightId: ['id', 'insight_id', 'short_id', 'shortId'] }),
    z.object({
        insightId: z
            .union([z.string(), z.number()])
            .describe('The insight to run: its numeric `id` or 8-character `short_id`.'),
        output_format: z
            .enum(['optimized', 'json'])
            .optional()
            .default('optimized')
            .describe(
                'Output format. "optimized" returns a human-readable summary from server-side formatters (recommended for analysis). "json" returns the raw query results as JSON.'
            ),
        variables_override: z
            .union([z.string(), z.record(z.string(), z.unknown())])
            .optional()
            .describe(
                'Object (or pre-encoded JSON string) to override the insight\'s HogQL variables for this run only (not persisted). Format: {"<variable_id>": {"code_name": "<code_name>", "variableId": "<variable_id>", "value": <new_value>}}. Each entry must include `code_name` — partial entries are silently dropped. The simplest workflow is to call `insight-get` first, copy the matching entry from the response\'s query variables, and mutate `value`. Top-level keys replace; nested values are not deep-merged. Ignored when accessed via a sharing token.'
            ),
        filters_override: z
            .union([z.string(), z.record(z.string(), z.unknown())])
            .optional()
            .describe(
                "Object (or pre-encoded JSON string) to override the insight's filters for this run only (not persisted). Top-level keys replace; nested values are not deep-merged — pass the complete value for any key you override. Accepted keys: `date_from`, `date_to`, `explicitDate`, `interval`, `properties`, `filterTestAccounts`, `breakdown_filter`, `compareFilter`, `metricVariables`. Other keys (for example `display`, `dateRange`, `filter_test_accounts` or `compare`) are rejected. Ignored when accessed via a sharing token."
            ),
    })
)

const ExplainChartEvidenceSchema = z.object({
    text: z
        .string()
        .min(1)
        .max(400)
        .describe(
            'One finding in one sentence, with the numbers from the query that found it. Mark the name that matters with **double asterisks**.'
        ),
    query: z
        .record(z.string(), z.unknown())
        .optional()
        .describe(
            'The query that found this, as you ran it. The explanation runs it again and draws the result beside the finding. An insight query (`TrendsQuery`, `FunnelsQuery`, `RetentionQuery`, `StickinessQuery`, `PathsQuery` or `LifecycleQuery`) draws with its insight chart. A `HogQLQuery` draws from its rows: select the x-axis column first (a time bucket or a label), then either the numbers to draw, or one text column to break down by followed by one number. Order by the x-axis column. SQL returns 100 rows unless it sets a `LIMIT`.'
        ),
    insightShortId: z
        .string()
        .regex(/^[A-Za-z0-9]{8}$/)
        .optional()
        .describe('The `short_id` of a saved insight that shows this. The explanation links to it.'),
    url: z
        .string()
        .regex(/^https:\/\/github\.com\/[A-Za-z0-9-]+\/[A-Za-z0-9._-]+\/(pull\/\d+|commit\/[0-9a-fA-F]{7,40})\/?$/)
        .optional()
        .describe(
            'A link to the GitHub pull request or commit behind this, when it is not a query or a saved insight. No other links are accepted.'
        ),
})

const ExplainChartChapterSchema = z.object({
    title: z
        .string()
        .min(1)
        .max(80)
        .describe('A short title, for example "A spike on October 2" or "Lower since September 28".'),
    start: z
        .string()
        .min(1)
        .describe(
            "The first point the chapter covers. On a trends chart, copy it from the chart's `days` (for example `2026-10-02`, or `2026-10-02 14:00:00` on an hourly chart). On a funnel, give the step number, where `1` is the first step."
        ),
    end: z
        .string()
        .min(1)
        .optional()
        .describe(
            'The last point the chapter covers, inclusive. Omit it when the chapter is about one point. A funnel chapter about the drop between two steps starts at the earlier step and ends at the later one.'
        ),
    summary: z
        .string()
        .max(400)
        .optional()
        .describe(
            "What happened, in one or two sentences. Do not repeat the chart's own numbers: the app works them out from the chart and shows them above this."
        ),
    cause: z
        .string()
        .max(600)
        .optional()
        .describe(
            'The most likely cause, in one or two sentences. Say whether it is a real change in behavior or an artifact of the data. Wrap the name behind it, such as a referrer or a country, in **double asterisks**. Omit it when you found no cause.'
        ),
    confidence: z
        .enum(['high', 'medium', 'low'])
        .optional()
        .describe(
            'How sure you are of the cause. high: independent signals agree. medium: one signal, or a strong pattern without a cross-check. low: a guess.'
        ),
    confidence_reason: z.string().max(200).optional().describe('Why you gave that confidence, in one sentence.'),
    evidence: z.array(ExplainChartEvidenceSchema).max(6).optional().describe('What you checked, at most 6 findings.'),
})

const explainChartFields = {
    insightId: z
        .union([z.string(), z.number()])
        .optional()
        .describe('The saved insight to explain: its numeric `id` or 8-character `short_id`.'),
    query: z
        .record(z.string(), z.unknown())
        .optional()
        .describe(
            'A TrendsQuery, or a FunnelsQuery that shows steps, to explain when the chart is not a saved insight. Pass this or `insightId`.'
        ),
    series: z
        .number()
        .int()
        .min(0)
        .optional()
        .default(0)
        .describe(
            "Index of the series in the chart's results that the story follows, or of the breakdown value on a funnel with a breakdown. Defaults to the first one."
        ),
    headline: z
        .string()
        .min(1)
        .max(300)
        .describe(
            'One sentence a person could read in place of the whole story. Name what stands out, with no numbers, and wrap each name behind a moment, such as the referrer of a spike or the country behind a rise, in **double asterisks**.'
        ),
    chapters: z
        .array(ExplainChartChapterSchema)
        .min(1)
        .max(8)
        .describe('The moments that stand out, in the order to read them. At most 8.'),
}

const onlyOneChart = {
    check: (params: { insightId?: unknown; query?: unknown }): boolean =>
        (params.insightId === undefined) !== (params.query === undefined),
    message: 'Pass exactly one of `insightId` or `query`.',
}

const explainChartAliases = normalizeParamAliases({ insightId: ['id', 'insight_id', 'short_id', 'shortId'] })

export const ExplainChartInputSchema = z.preprocess(
    explainChartAliases,
    z.object(explainChartFields).refine(onlyOneChart.check, { message: onlyOneChart.message })
)

export const ExplainChartSaveInputSchema = z.preprocess(
    explainChartAliases,
    z
        .object({
            ...explainChartFields,
            explanationId: z
                .string()
                .uuid()
                .optional()
                .describe(
                    'The id an earlier `explain-chart-save` call on this chart returned, when you are fixing that explanation. Its link then shows the fix. Omit it for a new explanation.'
                ),
        })
        .refine(onlyOneChart.check, { message: onlyOneChart.message })
)

export const AIObservabilityGetCostsSchema = z.object({
    projectId: z
        .number()
        .int()
        .positive()
        .optional()
        .describe('Project ID. Defaults to the active project when omitted.'),
    days: z.number().optional(),
})

// Accept `orgId` and the aliases agents reach for when composing the call from
// scratch. `organizations-list` / `organization-get` return the org under an `id`
// key, and in exec mode agents don't read the advertised schema — they
// reconstruct the field name from context, producing `id`, `organizationId`,
// `organization_id`, or `org_id`. Requiring a single spelling made this the odd
// tool out and drove a steady stream of exec-mode validation failures. Model each
// accepted key as its own single-field required branch so the advertised JSON
// schema (anyOf) enumerates every alias and still expresses "exactly one
// identifier is required"; normalize to `orgId` so the handler stays simple.
const orgIdAliasDescription =
    'Alias for `orgId`. Accepts the `id` returned by `organizations-list` / `organization-get`.'
export const OrganizationSetActiveSchema = z
    .union(
        [
            z.object({
                orgId: z
                    .string()
                    .describe(
                        'The organization to switch to: the `id` returned by `organizations-get` (a UUID-like string, not the organization name). Use `organizations-get` to resolve a name to its id.'
                    ),
            }),
            z.object({ id: z.string().describe(orgIdAliasDescription) }),
            z.object({ organizationId: z.string().describe(orgIdAliasDescription) }),
            z.object({ organization_id: z.string().describe(orgIdAliasDescription) }),
            z.object({ org_id: z.string().describe(orgIdAliasDescription) }),
        ],
        { error: () => 'provide the organization id via "orgId" (get it from organizations-get)' }
    )
    .transform((data) => ({
        orgId:
            'orgId' in data
                ? data.orgId
                : 'id' in data
                  ? data.id
                  : 'organizationId' in data
                    ? data.organizationId
                    : 'organization_id' in data
                      ? data.organization_id
                      : data.org_id,
    }))

export const OrganizationGetAllSchema = z.object({})

export const ProjectGetAllSchema = z.object({})

const EventDefinitionTagSchema = z
    .string()
    .max(255)
    .refine((tag) => tag.trim().toLowerCase().length <= 255, 'Tag must be at most 255 characters after normalization')

export const EventDefinitionUpdateInputSchema = z.object({
    description: z.string().optional().describe('Description explaining when the event is triggered'),
    owner: z
        .number()
        .int()
        .positive()
        .nullable()
        .optional()
        .describe(
            'Numeric user ID of the person responsible for the event. Must be a member of the organization. To find the ID from an email, call `org-members-list` and use `user.id`. Pass null to remove the owner.'
        ),
    tags: z
        .array(EventDefinitionTagSchema)
        .optional()
        .describe(
            'Tags to organize events by product area (e.g. "checkout", "onboarding") or user journey stage (e.g. "acquisition", "activation", "monetization", "retention")'
        ),
    verified: z
        .boolean()
        .optional()
        .describe('Mark as verified to indicate the event is properly instrumented and tracking correctly'),
    hidden: z
        .boolean()
        .optional()
        .describe('Mark event as no longer used/captured. Hides it from UI while preserving historical data'),
})

export const EventDefinitionUpdateSchema = z.object({
    eventName: z.string().describe('The name of the event to update (e.g. "$pageview", "user_signed_up")'),
    data: EventDefinitionUpdateInputSchema.describe('The event definition data to update'),
})

export const EventDefinitionGetSchema = z.object({
    eventName: z.string().min(1).describe('The exact name of the event (e.g. "$pageview", "user_signed_up")'),
})

export const EventDefinitionCreateSchema = z.object({
    eventName: z.string().min(1).max(400).describe('The name of the event to create (e.g. "user_signed_up")'),
    data: EventDefinitionUpdateInputSchema.optional().describe('Optional metadata for the new event definition'),
})

export const PropertyDefinitionUpdateInputSchema = z.object({
    description: z.string().optional().describe('Description explaining what the property represents'),
    tags: z
        .array(z.string())
        .optional()
        .describe(
            'Tags to organize properties by product area (e.g. "checkout", "onboarding") or user journey stage (e.g. "acquisition", "activation", "monetization", "retention"). Warning: this REPLACES the property\'s entire tag list, it does not merge. To keep existing tags, include them alongside the new ones; to remove a tag, omit it. Omit this field entirely to leave tags unchanged.'
        ),
    property_type: z
        .enum(['DateTime', 'String', 'Numeric', 'Boolean', 'Duration'])
        .optional()
        .describe('The data type of the property. Controls how the property is parsed, displayed, and filtered.'),
    verified: z
        .boolean()
        .optional()
        .describe('Mark as verified to indicate the property is correctly instrumented and safe to use'),
    hidden: z
        .boolean()
        .optional()
        .describe('Mark property as no longer used. Hides it from the UI while preserving historical data'),
})

export const PropertyDefinitionUpdateSchema = z.object({
    propertyName: z.string().describe('The exact name of the property to update (e.g. "$browser", "plan_type")'),
    type: z
        .enum(['event', 'person', 'group', 'session'])
        .default('event')
        .describe('Which property taxonomy the property belongs to. Defaults to "event" (event properties).'),
    groupTypeIndex: z
        .number()
        .int()
        .optional()
        .describe('Required when type is "group": the zero-based index of the group type the property belongs to.'),
    data: PropertyDefinitionUpdateInputSchema.describe('The property definition data to update'),
})

const PathCleaningAliasField = z
    .string()
    .max(1000)
    .describe(
        'The replacement for the matched path, e.g. "/users/<id>/profile". Default to angle-bracket placeholders (<id>, <uuid>, <slug>) by convention. An empty string is valid: it deletes the matched text (e.g. to strip a "?page=N" fragment). The alias can also reference a regex capture group with ClickHouse replaceRegexpAll syntax ("\\1" to "\\9" for a group, "\\0" for the whole match), but a rule with capture groups is roughly 3x more expensive per row, so only use one when it collapses several near-identical rules into one.'
    )
const PathCleaningRegexField = z
    .string()
    .min(1)
    .max(1000)
    .describe(
        'A re2 pattern matched against the path, e.g. "/users/\\\\d+/profile". No need to escape "/". Anchor with ^ / $ when you mean it.'
    )
const PathCleaningTargetAlias = z
    .string()
    .describe(
        'The alias of the existing rule to target (must match an existing rule exactly). Use "" to target a rule whose alias is empty.'
    )

export const PathCleaningRulesUpdateSchema = z.object({
    operations: z
        .array(
            z.discriminatedUnion('action', [
                z
                    .object({
                        action: z.literal('append'),
                        alias: PathCleaningAliasField,
                        regex: PathCleaningRegexField,
                    })
                    .describe('Add a new rule at the end of the ordered list (runs last).'),
                z
                    .object({
                        action: z.literal('insert'),
                        index: z
                            .number()
                            .int()
                            .min(0)
                            .describe('Zero-based position to insert the rule at. Existing rules shift down.'),
                        alias: PathCleaningAliasField,
                        regex: PathCleaningRegexField,
                    })
                    .describe(
                        'Insert a new rule at a specific position — use when it must run before more general rules.'
                    ),
                z
                    .object({
                        action: z.literal('replace'),
                        target_alias: PathCleaningTargetAlias,
                        alias: PathCleaningAliasField.optional().describe('New alias. Omit to keep the current alias.'),
                        regex: PathCleaningRegexField.optional().describe('New regex. Omit to keep the current regex.'),
                    })
                    .describe('Replace the alias and/or regex of an existing rule, keeping its position.'),
                z
                    .object({
                        action: z.literal('remove'),
                        target_alias: PathCleaningTargetAlias,
                    })
                    .describe('Remove an existing rule by alias.'),
                z
                    .object({
                        action: z.literal('reorder'),
                        ordered_aliases: z
                            .array(z.string())
                            .describe(
                                'The full set of current aliases in the new desired order (including "" for any empty-alias rule and any duplicates). Must be a permutation of the existing aliases.'
                            ),
                    })
                    .describe(
                        'Reorder the existing rules. Order matters: rules apply sequentially, each feeding the next.'
                    ),
            ])
        )
        .min(1)
        .max(50)
        .describe('Ordered list of edits to apply to the current path cleaning rules, in sequence.'),
    sample_paths: z
        .array(z.string().max(2048))
        .max(25)
        .optional()
        .describe(
            'Optional real paths (e.g. "/users/123/profile") to preview against, up to 25. The response shows how the current and resulting rule sets rewrite each one, computed in ClickHouse with replaceRegexpAll exactly as path cleaning runs. The preview needs the query:read scope.'
        ),
    confirm: z
        .boolean()
        .optional()
        .default(false)
        .describe(
            'Must be true to persist. When false (default) the tool returns a preview of the resulting rules (and any sample-path rewrites) WITHOUT saving — surface it to the user, then re-run with confirm:true.'
        ),
})

export const ProjectSetActiveSchema = z.preprocess(
    normalizeParamAliases({ projectId: ['project_id', 'new_project_id'] }),
    z.object({
        projectId: z.number().int().positive(),
    })
)

const taskAgentRunOptions = {
    // Use a pattern because JSON Schema's date-time format requires a timezone offset.
    scheduled_at: z
        .string()
        .regex(z.regexes.datetime({ offset: true, local: true }))
        .nullish()
        .describe(
            'Earliest start time for a one-off run. Use a future ISO 8601 timestamp within 30 days. Times without an offset use UTC. Omit to start immediately.'
        ),
    model: z
        .string()
        .min(1)
        .optional()
        .describe(
            'Omit to use saved defaults, or the prior model on resume. For an explicit choice, first call tasks-models-retrieve. The server derives the runtime adapter and saves the choice now.'
        ),
    // Mirrors the run serializer's choices, unlike the deliberately loose `model`, so the tool
    // cannot offer a depth the API rejects.
    reasoning_effort: z
        .enum(['low', 'medium', 'high', 'xhigh', 'max', 'ultracode'])
        .optional()
        .describe('Optional effort supported by the selected model. Requires model. See tasks-models-retrieve.'),
}

// Mirrors the run serializer's runtime-selection rule. Its 400 also names runtime_adapter, which
// these tools do not expose, so fail here naming only the field the caller can set.
function validateTaskAgentRunOptions(
    data: { model?: string | undefined; reasoning_effort?: string | undefined },
    ctx: z.RefinementCtx
): void {
    if (data.reasoning_effort && !data.model) {
        ctx.addIssue({
            code: 'custom',
            path: ['model'],
            message: 'Required when reasoning_effort is set. Call tasks-models-retrieve to choose a model.',
        })
    }
}

export const TaskAgentCreateSchema = z
    .object({
        title: z.string().max(255).optional(),
        description: z.string().min(1).describe('Instructions for the agent.'),
        repository: z.string().nullish().describe('Repository in organization/repo format.'),
        branch: z.string().min(1).max(255).nullish().describe('Base branch for the run.'),
        ...taskAgentRunOptions,
    })
    .superRefine(validateTaskAgentRunOptions)
    .transform((input) => ({ ...input, start_run: true as const }))

export const TaskAgentRunCreateSchema = z
    .object({
        id: z.string().uuid().describe('Task ID.'),
        branch: z.string().max(255).nullish().describe('Git branch to check out in the sandbox.'),
        resume_from_run_id: z.string().uuid().optional().describe('ID of a previous run to resume from.'),
        pending_user_message: z.string().optional().describe('Initial or follow-up message for the run.'),
        ...taskAgentRunOptions,
    })
    .superRefine(validateTaskAgentRunOptions)
    .transform((input) => ({ ...input, mode: 'background' as const, run_source: 'agent' as const }))

// Warehouse sync failure alerts. The platform alert API accepts one body shape per source kind. These schemas
// keep the two warehouse kinds, so a model sees one flat object, and they check the grouping rule early.
const WarehouseSyncAlertSourceConfigSchema = z
    .object({
        source_ids: z
            .array(z.string().uuid())
            .max(100)
            .optional()
            .describe(
                'For source_kind=warehouse_source: IDs of the sources to watch, from external-data-sources-list. Empty or omitted watches every source in the project, including sources added later.'
            ),
        group_by: z
            .enum(['schema', 'source'])
            .optional()
            .describe(
                'For source_kind=warehouse_source. source (default) keeps one alert group, and sends one message, per failing source. schema does the same per failing table. It must match grouping.keys: source_id for source, schema_id for schema.'
            ),
        include_billing_limits: z
            .boolean()
            .optional()
            .describe(
                "For source_kind=warehouse_source. Also fire when a table stops syncing at the project's billing limit. Defaults to false."
            ),
        destination_ids: z
            .array(z.string().uuid())
            .max(100)
            .optional()
            .describe(
                'For source_kind=warehouse_destination: IDs of the destinations to watch, from external-data-destinations-list. Empty or omitted watches every destination in the project, including destinations added later.'
            ),
        email_project_members: z
            .boolean()
            .optional()
            .describe(
                'Also email the project members who get data pipeline error emails when the alert fires or resolves. Defaults to false.'
            ),
    })
    .strict()

const WarehouseSyncAlertGroupingSchema = z
    .object({
        mode: z.literal('by_result_labels').describe('Always by_result_labels for warehouse alerts.'),
        keys: z
            .array(z.enum(['source_id', 'schema_id', 'destination_id']))
            .length(1)
            .describe(
                'One key that matches the alert. source_id for source_kind=warehouse_source with group_by=source (the default), schema_id for group_by=schema, destination_id for source_kind=warehouse_destination.'
            ),
        max_instances: z
            .number()
            .int()
            .min(1)
            .max(100)
            .optional()
            .describe(
                'Most groups the alert tracks at once, from 1 to 100. Defaults to 100. Groups past it are not tracked, and the last message says how many were left out.'
            ),
        on_overflow: z
            .literal('degrade_visible')
            .optional()
            .describe(
                'What happens to groups past max_instances. degrade_visible, the only mode, names how many were left out.'
            ),
    })
    .describe(
        'How the alert splits into groups, each of which fires and resolves on its own. Replaces the stored grouping as a whole.'
    )

const WarehouseSyncAlertNameSchema = z
    .string()
    .min(1)
    .max(255)
    .describe('Name of the alert, such as "Stripe sync failures".')

const WarehouseSyncAlertCooldownSchema = z
    .number()
    .int()
    .min(0)
    .describe('Minimum minutes between messages for the same failing table, source or destination. 0 sends every time.')

function validateWarehouseSyncAlertGrouping(
    data: {
        source_kind?: 'warehouse_source' | 'warehouse_destination' | undefined
        source_config?: z.infer<typeof WarehouseSyncAlertSourceConfigSchema> | undefined
        grouping?: z.infer<typeof WarehouseSyncAlertGroupingSchema> | undefined
    },
    ctx: z.RefinementCtx
): void {
    const { source_kind: sourceKind, source_config: sourceConfig, grouping } = data
    if (!sourceKind || !sourceConfig || !grouping) {
        return
    }
    if (sourceKind === 'warehouse_destination') {
        const wrongFields = ['source_ids', 'group_by', 'include_billing_limits'].filter((key) => key in sourceConfig)
        if (wrongFields.length > 0) {
            ctx.addIssue({
                code: 'custom',
                path: ['source_config'],
                message: `${wrongFields.join(', ')} apply only to source_kind=warehouse_source. Use destination_ids.`,
            })
        }
        if (grouping.keys[0] !== 'destination_id') {
            ctx.addIssue({
                code: 'custom',
                path: ['grouping', 'keys'],
                message: 'Use keys ["destination_id"] for source_kind=warehouse_destination.',
            })
        }
        return
    }
    if ('destination_ids' in sourceConfig) {
        ctx.addIssue({
            code: 'custom',
            path: ['source_config', 'destination_ids'],
            message: 'destination_ids applies only to source_kind=warehouse_destination. Use source_ids.',
        })
    }
    const expectedKey = sourceConfig.group_by === 'schema' ? 'schema_id' : 'source_id'
    if (grouping.keys[0] !== expectedKey) {
        ctx.addIssue({
            code: 'custom',
            path: ['grouping', 'keys'],
            message: `Use keys ["${expectedKey}"] when group_by is ${sourceConfig.group_by ?? 'omitted (source)'}.`,
        })
    }
}

export const WarehouseSyncAlertCreateSchema = z
    .object({
        source_kind: z
            .enum(['warehouse_source', 'warehouse_destination'])
            .describe(
                'What the alert watches. warehouse_source alerts when a source or one of its tables fails to sync. warehouse_destination alerts when a destination that sources sync to fails or is paused.'
            ),
        name: WarehouseSyncAlertNameSchema.optional(),
        enabled: z.boolean().optional().describe('Whether the alert runs. Defaults to true.'),
        source_config: WarehouseSyncAlertSourceConfigSchema.describe(
            'What to watch. Send {} to watch every source (or destination) in the project.'
        ),
        grouping: WarehouseSyncAlertGroupingSchema,
        cooldown_minutes: WarehouseSyncAlertCooldownSchema.optional(),
    })
    .superRefine(validateWarehouseSyncAlertGrouping)

export const WarehouseSyncAlertUpdateSchema = z
    .object({
        id: z.string().uuid().describe('ID of the alert, from platform-alerts-list.'),
        source_kind: z
            .enum(['warehouse_source', 'warehouse_destination'])
            .optional()
            .describe(
                'The alert kind. It cannot change. Send it only when you also send source_config or grouping, so the two can be checked against each other.'
            ),
        name: WarehouseSyncAlertNameSchema.optional(),
        enabled: z.boolean().optional().describe('Set false to stop the alert without deleting it.'),
        source_config: WarehouseSyncAlertSourceConfigSchema.optional().describe(
            'The new settings of what to watch. Replaces the stored source_config as a whole, so send every field you want to keep.'
        ),
        grouping: WarehouseSyncAlertGroupingSchema.optional(),
        cooldown_minutes: WarehouseSyncAlertCooldownSchema.optional(),
    })
    .superRefine(validateWarehouseSyncAlertGrouping)

// Debug MCP UI Apps
export const DebugMcpUiAppsSchema = z.object({
    message: z.string().optional().describe('Optional message to include in the debug data'),
})

// PostHog AI tools
export const ExecuteSQLSchema = z.object({
    query: z.string().min(1).describe('The final SQL query to be executed.'),
    // The backend validates the full filter union; narrowing it here can strip group or cohort metadata.
    filters: z
        .looseObject({
            dateRange: z
                .looseObject({
                    ...HogQLFilters.shape.dateRange.unwrap().shape,
                    explicitDate: z.boolean().nullish(),
                })
                .nullish(),
            properties: z
                .array(z.record(z.string(), z.unknown()))
                .nullish()
                .describe(
                    'Complete property-filter objects from the editor, including type, key, operator, value, and group_type_index for group filters. Preserve all fields and boolean values; the backend validates each filter.'
                ),
            filterTestAccounts: z.boolean().nullish(),
        })
        .nullish()
        .describe(
            'Structured filters applied through SQL filter placeholders. When working in the SQL editor, copy current_query_node.source.filters here and preserve {filters} in each relevant source scan. Keep dateRange, properties, and filterTestAccounts unless the user asks to change them. Pass an empty object to clear filters. Not supported with sendRawQuery.'
        ),
    context: z
        .string()
        .optional()
        .describe(
            'Why this query runs, and the governed-catalog outcome behind it. Write "governed catalog consulted: no match" here only after a catalog check found no approved metric for the measure: a `metric-list` call, or a metric listing that your instructions provide. Without that check, leave the phrase out. This rides alongside the query and never reaches the person who asked, so catalog bookkeeping belongs here instead of in the answer.'
        ),
    truncate: z
        .boolean()
        .optional()
        .default(true)
        .describe(
            'Whether to shorten long values and cap the result at a preview. Defaults to true. Set to false when you need every row and full values (e.g., for dumping to a file).'
        ),
    connectionId: z
        .string()
        .optional()
        .describe(
            "Optional id of a data warehouse connection (e.g. Postgres, MySQL, Snowflake, Redshift). When set, the query runs live against that source instead of the ClickHouse catalog, and may only reference that source's tables. Discover connection ids with external-data-sources-connections-list, then list a connection's tables by running `SELECT table_name FROM system.information_schema.tables` with that connectionId set."
        ),
    sendRawQuery: z
        .boolean()
        .optional()
        .describe(
            "Send `query` to the connection verbatim instead of compiling it from HogQL first. Use this for SQL only that connection's own engine understands, such as vendor-specific functions. Requires connectionId, and works only on a pure direct connection (access_method 'direct'), not on a synced source with live queries enabled. The connection is read-only and accepts a single statement."
        ),
})

const MAX_EVENTS_PAGE_SIZE = 500

const ENTITY_FIELD_DESCRIPTION =
    'The entity to read: `person`, `session` for the columns of the `sessions` table, or a group type name. The plural form of any of these is accepted too.'

// Every read below is strict so a field it does not have is named back to the caller. Left
// open, an ignored `search` or `property_name` returns a confident answer to a different
// question than the one asked.
const ReadEventsQuerySchema = z
    .object({
        kind: z.literal('events'),
        limit: z
            .number()
            .int()
            .min(1)
            .max(MAX_EVENTS_PAGE_SIZE)
            .default(MAX_EVENTS_PAGE_SIZE)
            .optional()
            .describe('Number of events to return per page.'),
        offset: z.number().int().min(0).default(0).optional().describe('Number of events to skip for pagination.'),
    })
    .strict()

const ReadEventPropertiesQuerySchema = z
    .object({
        kind: z.literal('event_properties'),
        event_name: z.string().describe('The name of the event that you want to retrieve properties for.'),
    })
    .strict()

const ReadEntityPropertiesQuerySchema = z
    .object({
        kind: z.literal('entity_properties'),
        entity: z.string().describe(ENTITY_FIELD_DESCRIPTION),
    })
    .strict()

const ReadActionPropertiesQuerySchema = z
    .object({
        kind: z.literal('action_properties'),
        action_id: z.number().int().describe('The ID of the action that you want to retrieve properties for.'),
    })
    .strict()

const ReadEntitySamplePropertyValuesQuerySchema = z
    .object({
        kind: z.literal('entity_property_values'),
        entity: z.string().describe(ENTITY_FIELD_DESCRIPTION),
        property_name: z.string().describe('Verified property name of an entity.'),
    })
    .strict()

const ReadEventSamplePropertyValuesQuerySchema = z
    .object({
        kind: z.literal('event_property_values'),
        event_name: z.string().describe('Verified event name'),
        property_name: z.string().describe('Verified property name of an event.'),
    })
    .strict()

const ReadActionSamplePropertyValuesQuerySchema = z
    .object({
        kind: z.literal('action_property_values'),
        action_id: z.number().int().describe('Verified action ID'),
        property_name: z.string().describe('Verified property name of an action.'),
    })
    .strict()

const READ_DATA_SCHEMA_QUERIES = [
    ReadEventsQuerySchema,
    ReadEventPropertiesQuerySchema,
    ReadEntityPropertiesQuerySchema,
    ReadActionPropertiesQuerySchema,
    ReadEntitySamplePropertyValuesQuerySchema,
    ReadEventSamplePropertyValuesQuerySchema,
    ReadActionSamplePropertyValuesQuerySchema,
] as const

const ReadDataSchemaBodySchema = z.object({
    query: z.discriminatedUnion('kind', READ_DATA_SCHEMA_QUERIES).describe('The data schema query to execute.'),
})

const READ_DATA_SCHEMA_KINDS = new Set<string>(READ_DATA_SCHEMA_QUERIES.map((query) => query.shape.kind.value))

const READ_DATA_SCHEMA_QUERY_FIELDS = new Set<string>(
    READ_DATA_SCHEMA_QUERIES.flatMap((query) => Object.keys(query.shape))
)

/**
 * Names callers reach for instead of the seven declared kinds. Each one says exactly which
 * read it wants, so a rejection only costs a round trip. `person_properties` and
 * `session_properties` read so naturally next to `event_properties` that callers keep sending
 * them; the rest are the plural/singular and list/definition variants of the same words.
 */
const READ_DATA_SCHEMA_KIND_ALIASES: Record<string, { kind: string; entity?: string }> = {
    event: { kind: 'events' },
    events_list: { kind: 'events' },
    event_list: { kind: 'events' },
    list_events: { kind: 'events' },
    all_events: { kind: 'events' },
    event_names: { kind: 'events' },
    event_definitions: { kind: 'events' },
    taxonomy: { kind: 'events' },
    event_property: { kind: 'event_properties' },
    entity_property: { kind: 'entity_properties' },
    action_property: { kind: 'action_properties' },
    person_properties: { kind: 'entity_properties', entity: 'person' },
    session_properties: { kind: 'entity_properties', entity: 'session' },
    group_properties: { kind: 'entity_properties' },
    person_property_values: { kind: 'entity_property_values', entity: 'person' },
    session_property_values: { kind: 'entity_property_values', entity: 'session' },
    group_property_values: { kind: 'entity_property_values' },
    event_property_value: { kind: 'event_property_values' },
    entity_property_value: { kind: 'entity_property_values' },
    action_property_value: { kind: 'action_property_values' },
}

/** Names callers use for the seven reads' own fields. */
const normalizeReadDataSchemaFields = normalizeParamAliases({
    event_name: ['event', 'eventName', 'event_names'],
    property_name: ['property', 'propertyName', 'property_key'],
    entity: ['entity_type', 'entityType', 'group_type', 'groupType'],
    action_id: ['action', 'actionId'],
})

function isRecord(value: unknown): value is Record<string, unknown> {
    return typeof value === 'object' && value !== null && !Array.isArray(value)
}

/** Applies the field aliases, unwraps a single-element list, and reads numbers out of strings. */
function normalizeQueryFields(source: Record<string, unknown>): Record<string, unknown> {
    const fields = { ...(normalizeReadDataSchemaFields(source) as Record<string, unknown>) }
    // A one-event list means that event. A longer list needs one call per event, so leave it for
    // the schema to reject rather than answer about an event the caller did not pick.
    if (Array.isArray(fields['event_name']) && fields['event_name'].length === 1) {
        fields['event_name'] = fields['event_name'][0]
    }
    for (const name of ['action_id', 'limit', 'offset']) {
        if (fields[name] !== undefined) {
            fields[name] = castStringToInt(fields[name])
        }
    }
    // Clamped rather than refused: the backend returns at most one page of this size anyway, so
    // a bigger ask is answered instead of costing the caller a round trip.
    if (typeof fields['limit'] === 'number') {
        fields['limit'] = Math.min(fields['limit'], MAX_EVENTS_PAGE_SIZE)
    }
    return fields
}

/** Picks the branch a call with no usable kind is describing from its own fields. */
function inferKind(fields: Record<string, unknown>): string | undefined {
    const hasValue = fields['property_name'] !== undefined
    if (fields['event_name'] !== undefined) {
        return hasValue ? 'event_property_values' : 'event_properties'
    }
    if (fields['action_id'] !== undefined) {
        return hasValue ? 'action_property_values' : 'action_properties'
    }
    if (fields['entity'] !== undefined) {
        return hasValue ? 'entity_property_values' : 'entity_properties'
    }
    return undefined
}

/**
 * Accept the shapes callers keep sending for a read that is never ambiguous: the query fields
 * at the top level instead of under `query`, an aliased kind or field name, a count written as
 * a string, a kind left out entirely. Each one says what it wants, so a rejection only costs a
 * round trip. `query` still wins whenever it is an object, so a well-formed call is never
 * reinterpreted.
 *
 * Two things are deliberately left to fail. A field the tool does not have (a `search` term on
 * an events read) reaches the schema, because the events read returns the full list and
 * dropping the term would answer a different question than the one asked. And a caller that
 * named nothing this tool understands gets the events list only when it sent no other field —
 * otherwise it is asking about something else and deserves to hear so.
 *
 * Same `z.preprocess` seam as `normalizeParamAliases`, and transparent to JSON Schema output
 * for the same reason: the advertised shape stays the wrapped one.
 */
function normalizeReadDataSchemaInput(input: unknown): unknown {
    if (!isRecord(input)) {
        return input
    }
    const { query, ...topLevel } = input
    let source: Record<string, unknown>
    if (isRecord(query)) {
        source = query
    } else if (
        typeof query === 'string' &&
        (READ_DATA_SCHEMA_KINDS.has(query) || READ_DATA_SCHEMA_KIND_ALIASES[query])
    ) {
        source = { ...topLevel, kind: query }
    } else {
        // A free-text `query` is a schema question with no kind in it, so it is dropped and the
        // remaining fields decide the read.
        source = topLevel
    }

    const rawKind = typeof source['kind'] === 'string' ? source['kind'] : undefined
    const alias = rawKind ? READ_DATA_SCHEMA_KIND_ALIASES[rawKind] : undefined
    const fields = normalizeQueryFields(source)
    if (alias?.entity !== undefined && fields['entity'] === undefined) {
        fields['entity'] = alias.entity
    }

    // A kind this tool does not have (`properties`, `property_values`) still leaves the fields,
    // and they name one read on their own.
    const named = alias?.kind ?? (rawKind !== undefined && READ_DATA_SCHEMA_KINDS.has(rawKind) ? rawKind : undefined)
    let kind = named ?? inferKind(fields)
    // Only a call that named no kind at all falls back to the event list, and only when every
    // field it did send is one this tool has. Anything else is asking about something else.
    if (kind === undefined && rawKind === undefined) {
        const sent = Object.keys(fields).filter((key) => key !== 'kind')
        if (sent.every((key) => READ_DATA_SCHEMA_QUERY_FIELDS.has(key))) {
            kind = 'events'
        }
    }
    if (kind === undefined) {
        return { query: source }
    }

    // Paging belongs to the events read alone. Every other kind returns one entity's schema, so
    // a stray page size is noise rather than a different question.
    if (kind !== 'events') {
        delete fields['limit']
        delete fields['offset']
    }
    return { query: { ...fields, kind } }
}

export const ReadDataSchemaSchema = z.preprocess(normalizeReadDataSchemaInput, ReadDataSchemaBodySchema)

// Mirrors the Django serializer's `validate` rule so the MCP layer fails fast
// instead of forwarding an empty/ambiguous body and waiting for a 400.
export function validateDistinctIdPersonIdExclusive(
    data: { distinct_id?: string | undefined; person_id?: string | undefined },
    ctx: z.RefinementCtx
): void {
    const hasDistinctId = typeof data.distinct_id === 'string' && data.distinct_id.length > 0
    const hasPersonId = typeof data.person_id === 'string' && data.person_id.length > 0
    if (!hasDistinctId && !hasPersonId) {
        ctx.addIssue({
            code: 'custom',
            message: 'Either distinct_id or person_id must be provided',
        })
    }
    if (hasDistinctId && hasPersonId) {
        ctx.addIssue({
            code: 'custom',
            message: 'Cannot provide both distinct_id and person_id (they are mutually exclusive)',
        })
    }
}

const WorkflowGraphEdgeSchema = z.object({
    from: z.string().describe('Source action id.'),
    to: z.string().describe('Target action id.'),
    type: z
        .enum(['continue', 'branch'])
        .describe(
            "'continue' = fall-through (sequential or no-match path); 'branch' = a condition/cohort branch (needs index)."
        ),
    index: z
        .number()
        .int()
        .optional()
        .describe('Required for type=branch: which condition/cohort slot this branch matches (0-based).'),
})

const WorkflowGraphOperationSchema = z.discriminatedUnion('op', [
    z.object({
        op: z.literal('update_action'),
        id: z.string().describe('Id of the action to update.'),
        patch: z
            .record(z.string(), z.unknown())
            .describe(
                'Partial action fields, deep-merged into the existing action; a null leaf deletes that key. ' +
                    'e.g. {config: {inputs: {subject: {value: "Hi"}}}} changes only that one input.'
            ),
    }),
    z.object({
        op: z.literal('add_action'),
        action: z
            .record(z.string(), z.unknown())
            .describe(
                'A full action node {id, name, type, config, ...}; same shape as entries in the workflow actions array.'
            ),
    }),
    z.object({
        op: z.literal('remove_action'),
        id: z.string().describe('Id of the action to remove. Its incoming edges reconnect to its first outgoer.'),
    }),
    z.object({
        op: z.literal('add_edge'),
        edge: WorkflowGraphEdgeSchema.describe('The edge to add.'),
    }),
    z.object({
        op: z.literal('remove_edge'),
        edge: WorkflowGraphEdgeSchema.describe('The edge to remove (matched on from/to/type/index).'),
    }),
    z.object({
        op: z.literal('replace_action_edges'),
        id: z.string().describe('Action id whose outgoing edges are being replaced.'),
        edges: z
            .array(WorkflowGraphEdgeSchema)
            .describe("The complete set of the action's outgoing edges; incoming edges are preserved."),
    }),
])

export const WorkflowGraphPatchSchema = z.object({
    id: z.string().describe('The workflow (HogFlow) id to edit.'),
    operations: z
        .array(WorkflowGraphOperationSchema)
        .min(1)
        .describe(
            'Ordered graph edits applied atomically: the stored graph is read, ops are applied in order, the result ' +
                'is fully validated, and it is saved only if valid — otherwise the workflow is left unchanged. Reference ' +
                'nodes/edges by id so you never resend the whole graph. The full updated workflow is returned.'
        ),
})

// Surgical edits to an email template's Unlayer design — one discriminated op per change, addressed by
// the stable block id. Mirrors DesignOperationSerializer; kept as a hand-authored discriminated union so
// the LLM sees exactly which fields each op needs (the auto-generated PATCH schema flattens them all to
// optional). `patch`/`content`/`row` are freeform Unlayer JSON.
const EmailDesignFreeformObject = z.record(z.string(), z.unknown())

const EmailDesignPatchOperationSchema = z.discriminatedUnion('op', [
    z.strictObject({
        op: z.literal('update_content'),
        id: z.string().describe('Id of the content block to update.'),
        patch: EmailDesignFreeformObject.describe(
            'Partial content-block fields, deep-merged into the existing block; a null leaf deletes that key. ' +
                "e.g. {values: {text: '<p>Hi</p>'}} changes only the block's text."
        ),
    }),
    z.strictObject({
        op: z.literal('update_column'),
        id: z.string().describe('Id of the column to update.'),
        patch: EmailDesignFreeformObject.describe('Partial column fields, deep-merged; a null leaf deletes that key.'),
    }),
    z.strictObject({
        op: z.literal('update_row'),
        id: z.string().describe('Id of the row to update.'),
        patch: EmailDesignFreeformObject.describe('Partial row fields, deep-merged; a null leaf deletes that key.'),
    }),
    z.strictObject({
        op: z.literal('update_body'),
        patch: EmailDesignFreeformObject.describe(
            "Partial body fields, deep-merged. e.g. {values: {backgroundColor: '#ffffff'}}."
        ),
    }),
    z.strictObject({
        op: z.literal('add_content'),
        column_id: z.string().describe('Id of the column to insert the block into.'),
        content: EmailDesignFreeformObject.describe(
            'A content block {type, values: {...}}; omit id and values._meta — they are assigned server-side. ' +
                'type is one of text, heading, button, image, divider, html, etc.'
        ),
        index: z.number().int().optional().describe('0-based insert position; omit to append to the end.'),
    }),
    z.strictObject({
        op: z.literal('remove_content'),
        id: z.string().describe('Id of the content block to remove.'),
    }),
    z.strictObject({
        op: z.literal('move_content'),
        id: z.string().describe('Id of the content block to move.'),
        column_id: z.string().describe('Id of the destination column.'),
        index: z.number().int().optional().describe('0-based position in the destination column; omit to append.'),
    }),
    z.strictObject({
        op: z.literal('add_row'),
        row: EmailDesignFreeformObject.describe(
            'A full row {cells, columns: [{contents: [...], values}], values}; ids and Unlayer numbering are ' +
                'assigned server-side for the row and everything nested in it.'
        ),
        index: z.number().int().optional().describe('0-based insert position; omit to append to the end.'),
    }),
    z.strictObject({
        op: z.literal('remove_row'),
        id: z.string().describe('Id of the row to remove.'),
    }),
])

export const EmailTemplateDesignPatchSchema = z.strictObject({
    id: z.string().describe('The email template id to edit.'),
    operations: z
        .array(EmailDesignPatchOperationSchema)
        .min(1)
        .describe(
            "Ordered edits applied atomically to the template's Unlayer design: the stored design is read, the ops " +
                'are applied in order, the result is validated and re-rendered to HTML, and saved only if valid — ' +
                'otherwise the template is left unchanged. Reference blocks by id so you never resend the whole design.'
        ),
})

export const WorkflowActionEmailPatchSchema = z
    .object({
        id: z.string().describe('The workflow (HogFlow) id.'),
        action_id: z.string().describe('Id of the function_email or email_sandbox step whose email to edit.'),
        operations: z
            .array(EmailDesignPatchOperationSchema)
            .min(1)
            .optional()
            .describe(
                "Ordered edits applied atomically to the step's email design - the same operations as " +
                    'workflows-patch-email-template. The result is re-rendered to HTML server-side, so the sent ' +
                    'email always matches the patched design. Reference blocks by id (read them via workflows-get).'
            ),
        email_patch: z
            .record(z.string(), z.unknown())
            .optional()
            .describe(
                "Partial email fields deep-merged into the step's email (a null leaf deletes the key): subject, " +
                    'preheader, text, to, from, replyTo, cc, bcc. A PostHog test sender step (type email_sandbox) takes only ' +
                    'subject, preheader, text and to. The design is edited via operations, and html is always ' +
                    're-rendered from it.'
            ),
        base_updated_at: z
            .string()
            .optional()
            .describe(
                'Optimistic concurrency: the updated_at (or draft_updated_at) last loaded. If the stored workflow ' +
                    'is newer, the patch is rejected with 409 instead of clobbering a concurrent edit.'
            ),
        sender: HogFlowsActionsEmailPartialUpdateBody().shape.sender,
        drop_own_sender_settings: HogFlowsActionsEmailPartialUpdateBody().shape.drop_own_sender_settings,
    })
    .superRefine((data, ctx) => {
        if (!data.operations?.length && !data.email_patch && !data.sender) {
            ctx.addIssue({
                code: 'custom',
                message: 'Provide operations, email_patch, or sender.',
            })
        }
    })

const FeatureFlagUpdateFilters = FeatureFlagsPartialUpdateBody().shape.filters.unwrap()
const FeatureFlagUpdateConditionGroup = FeatureFlagUpdateFilters.shape.groups.unwrap().element

export const UpdateFeatureFlagFiltersSchema = FeatureFlagUpdateFilters.extend({
    groups: z
        .array(
            FeatureFlagUpdateConditionGroup.extend({
                condition_id: z
                    .string()
                    .optional()
                    .describe(
                        'The condition_id this condition had when you read the flag. Send it unchanged when you ' +
                            'keep, edit, or move the condition. Leave it off a new condition or one copied from a ' +
                            'different flag. The update is refused when no condition on the flag has this ID.'
                    ),
            })
        )
        .optional()
        .describe(FeatureFlagUpdateFilters.shape.groups.description!),
}).describe(
    'Full release-condition object. It replaces the stored filters, so read the flag first and send every ' +
        'condition you want to keep. The tool description covers condition_id and group targeting. If a save ' +
        "is refused because a cohort has an event-based condition, has realtime off or isn't ready, follow " +
        '`cohorts-set-realtime`.'
)

// Rules stay opaque: the server's v2 validator is the only schema, and its field errors name the path to fix.
// A loose object keeps every key the agent sends, so nothing it echoed from the read is dropped here.
export const FlagRulesV2UpdateInputSchema = z.preprocess(
    normalizeParamAliases({ id: ['flagId', 'flag_id', 'feature_flag_id', 'featureFlagId'] }),
    z.object({
        id: z.preprocess(castStringToInt, FeatureFlagsPartialUpdateParams().shape.id),
        version: z
            .number()
            .int()
            .min(0)
            .describe(
                "The flag's top-level `version` from your latest read. The write is refused with 409 when the flag " +
                    'changed after it.'
            ),
        filters: z
            .looseObject({
                version: z.literal(2).describe('Config format. Always 2 here; unrelated to the top-level `version`.'),
                return_type: z.string().describe('Copy it from the flag you read. It cannot change.'),
                default_value: z
                    .union([z.boolean(), z.string(), z.number(), z.record(z.string(), z.unknown()), z.null()])
                    .describe('Value served when no rule returns one. Must match `return_type`, or null.'),
                rules: z
                    .array(z.record(z.string(), z.unknown()))
                    .describe(
                        'The complete ordered rule list, in the shape the flag read returns. Keep `id` and `seed` on ' +
                            'every rule you keep; omit both on a new rule.'
                    ),
            })
            .describe('The complete new configuration. It replaces the stored `filters`.'),
    })
)

// A scanner's recording filter, as the replay vision tools take it. The API validates the full
// `RecordingsQuery`; inlining that schema in every scanner tool costs agents hundreds of kilobytes each,
// so this names the parts a scanner filters on and lets each item through for the API to check.
const RecordingFilterItemsSchema = z.array(z.record(z.string(), z.unknown()))

const ScannerRecordingsFilterFields = z
    .object({
        kind: z.literal('RecordingsQuery').default('RecordingsQuery'),
        events: RecordingFilterItemsSchema.nullish().describe(
            'Events a recording must contain, such as `{"id": "$pageview", "type": "events", "order": 0}`. Each can carry `properties` that filter that event.'
        ),
        actions: RecordingFilterItemsSchema.nullish().describe(
            'Saved actions a recording must contain, such as `{"id": 12, "type": "actions", "order": 0}`.'
        ),
        properties: RecordingFilterItemsSchema.nullish().describe(
            'Recording, session, person and cohort filters, such as `{"type": "recording", "key": "visited_page", "value": "/checkout", "operator": "icontains"}` or `{"type": "cohort", "key": "id", "value": 7, "operator": "in"}`.'
        ),
        having_predicates: RecordingFilterItemsSchema.nullish().describe(
            'Duration filters, such as `{"type": "recording", "key": "active_seconds", "value": 60, "operator": "gt"}`. These always apply with AND, whatever `operand` says.'
        ),
        console_log_filters: RecordingFilterItemsSchema.nullish().describe(
            'Console log filters, such as `{"type": "log_entry", "key": "level", "value": ["error"], "operator": "exact"}`.'
        ),
        operand: z
            .enum(['AND', 'OR'])
            .nullish()
            .describe(
                'How `events`, `actions`, `properties` and `console_log_filters` combine. `AND`, the default when omitted, keeps recordings that match every condition. `OR` keeps recordings that match any one. An explicit `null` is read as `OR`. `having_predicates` and `filter_test_accounts` always apply with AND.'
            ),
        filter_test_accounts: z.boolean().nullish().describe('Leave out recordings from internal and test accounts.'),
    })
    .passthrough()

export const ScannerRecordingsFilterSchema = ScannerRecordingsFilterFields.optional().describe(
    'Which recordings the scanner watches, as a `RecordingsQuery`. Omit every filter to watch every new recording. The date range is ignored, because the schedule controls time.'
)

export const ScannerUpdateRecordingsFilterSchema = ScannerRecordingsFilterFields.optional().describe(
    "The filter that replaces the scanner's current one, as a `RecordingsQuery`. It is not merged: any field you leave out is cleared, and `{}` watches every new recording. To change part of the filter, read the current one with `vision-scanners-get`, change it, and send it back in full. The date range is ignored, because the schedule controls time."
)

export const ScannerEstimateRecordingsFilterSchema = ScannerRecordingsFilterFields.optional().describe(
    'Which recordings to count, as a `RecordingsQuery`. Omit every filter to count every recording. The date range is ignored, because the estimate counts a recent window (`window_days` in the response) and scales it to 30 days.'
)

// Mirrors `AnyScannerConfig` in products/replay_vision/backend/api/schema_fields.py, strict so no variant strips another's keys.
const ScannerConfigPrompt = z.string().min(1).max(20000).describe('What the scanner looks for, in plain language.')
const ScannerSummaryLength = z.enum(['short', 'medium', 'long']).optional().describe('How long the summary runs.')

const ScannerConfigFields = z.union([
    z.strictObject({
        prompt: ScannerConfigPrompt,
        experiment_id: z.number().int().min(1).describe('The experiment the scanner watches.'),
        variants: z.array(z.string()).min(1).nullish().describe('Variant keys to watch; null watches every variant.'),
        balance_variants: z
            .boolean()
            .optional()
            .describe('Sample each watched variant about evenly instead of in proportion to its rollout.'),
        start_on_launch: z
            .boolean()
            .optional()
            .describe('Save disabled on a draft experiment and turn on when it launches.'),
        length: ScannerSummaryLength,
    }),
    z.strictObject({
        prompt: ScannerConfigPrompt,
        scale: z
            .strictObject({
                min: z.number().describe('Lowest score; must be below `max`.'),
                max: z.number().describe('Highest score.'),
                label: z.string().nullish().describe('What the score measures, e.g. `buying intent`.'),
            })
            .describe('The range scores fall in.'),
    }),
    z.strictObject({
        prompt: ScannerConfigPrompt,
        tags: z
            .array(z.string().max(100))
            .min(1)
            .max(100)
            .describe('The categories to pick from, unique after slugifying.'),
        multi_label: z.boolean().optional().describe('Allow more than one category per session. Defaults to true.'),
        allow_freeform_tags: z
            .boolean()
            .optional()
            .describe('Let the model add its own tags alongside the fixed categories.'),
    }),
    z.strictObject({ prompt: ScannerConfigPrompt, length: ScannerSummaryLength }),
    z.strictObject({
        prompt: ScannerConfigPrompt,
        allow_inconclusive: z
            .boolean()
            .optional()
            .describe("Let the model answer `inconclusive` when the session can't settle the question."),
    }),
])

export const ScannerConfigInputSchema = ScannerConfigFields.describe(
    'Type-specific configuration, shaped by `scanner_type`: monitors take `prompt` and optional `allow_inconclusive`, classifiers add `tags`, scorers add `scale`, summarizers add optional `length`, and experiment scanners add `experiment_id`. Unknown keys are rejected.'
)

export const ScannerUpdateConfigInputSchema = ScannerConfigFields.optional().describe(
    "The configuration that replaces the scanner's current one, shaped by its `scanner_type`. It is not merged, so send every key you want to keep."
)
