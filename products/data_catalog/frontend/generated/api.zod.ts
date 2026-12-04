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

/**
 * Trust marks on warehouse tables and views. Reads exclude soft-deleted targets.
 */
export const dataCatalogCertificationsCreateBodyProposedStatusDefault = `certified`

export const DataCatalogCertificationsCreateBody = /* @__PURE__ */ zod
    .object({
        table_id: zod.uuid().optional().describe('Warehouse table id to certify (XOR the other targets).'),
        saved_query_id: zod.uuid().optional().describe('Warehouse view (saved query) id to certify.'),
        table_name: zod.string().optional().describe('Queryable HogQL table name; 409 with candidates if ambiguous.'),
        view_name: zod.string().optional().describe('Queryable HogQL view name; 409 with candidates if ambiguous.'),
        notes: zod.string().optional().describe('Why this mark exists.'),
        proposed_status: zod
            .enum(['certified', 'deprecated'])
            .describe('\* `certified` - certified\n\* `deprecated` - deprecated')
            .default(dataCatalogCertificationsCreateBodyProposedStatusDefault)
            .describe(
                "Intent of the proposal: 'certified' to propose trusting this source, 'deprecated' to propose avoiding it (e.g. a stale or wrong source).\n\n\* `certified` - certified\n\* `deprecated` - deprecated"
            ),
    })
    .describe('Input for proposing a certification: address the target by id or (convenience) by name.')

/**
 * Stores joins that an agent took from the project's source code, for the tables of a warehouse source: a relation the database does not enforce, a column that stores another source's id, or the column the code passes to PostHog identify. Each candidate names its tables and columns the way the sources list them, so the tables do not need to have synced. A few minutes later, each candidate is checked once against the synced data, and the ones that match become relationship proposals. The call stores nothing when any candidate names a table or column that its source does not have.
 * @summary Send joins taken from the project's code
 */
export const dataCatalogJoinCandidatesCreateBodyCandidatesItemTableNameMax = 400

export const dataCatalogJoinCandidatesCreateBodyCandidatesItemColumnNameMax = 400

export const dataCatalogJoinCandidatesCreateBodyCandidatesItemTargetTableNameDefault = ``
export const dataCatalogJoinCandidatesCreateBodyCandidatesItemTargetTableNameMax = 400

export const dataCatalogJoinCandidatesCreateBodyCandidatesItemTargetColumnNameDefault = ``
export const dataCatalogJoinCandidatesCreateBodyCandidatesItemTargetColumnNameMax = 400

export const dataCatalogJoinCandidatesCreateBodyCandidatesMax = 200

export const DataCatalogJoinCandidatesCreateBody = /* @__PURE__ */ zod.object({
    source_id: zod
        .uuid()
        .describe('The warehouse source that holds the tables the joins start from, such as the app database.'),
    candidates: zod
        .array(
            zod.object({
                table_name: zod
                    .string()
                    .max(dataCatalogJoinCandidatesCreateBodyCandidatesItemTableNameMax)
                    .describe(
                        'The table the join starts from, named exactly as external-data-sources-db-schema lists it for source_id.'
                    ),
                column_name: zod
                    .string()
                    .max(dataCatalogJoinCandidatesCreateBodyCandidatesItemColumnNameMax)
                    .describe(
                        'The column of that table that holds the join key, named exactly as the source lists it.'
                    ),
                target_kind: zod
                    .enum(['table', 'persons'])
                    .describe('\* `table` - Table\n\* `persons` - Persons')
                    .describe(
                        'table: the column holds a key of a table in a warehouse source of this project, which can be source_id itself. persons: the column holds the distinct_id that the code passes to PostHog identify.\n\n\* `table` - Table\n\* `persons` - Persons'
                    ),
                target_source_id: zod
                    .uuid()
                    .nullish()
                    .describe(
                        'The warehouse source of the target table. Required for target_kind table. Leave it empty for persons.'
                    ),
                target_table_name: zod
                    .string()
                    .max(dataCatalogJoinCandidatesCreateBodyCandidatesItemTargetTableNameMax)
                    .default(dataCatalogJoinCandidatesCreateBodyCandidatesItemTargetTableNameDefault)
                    .describe(
                        'The target table, named exactly as external-data-sources-db-schema lists it for target_source_id. Required for target_kind table. Leave it empty for persons.'
                    ),
                target_column_name: zod
                    .string()
                    .max(dataCatalogJoinCandidatesCreateBodyCandidatesItemTargetColumnNameMax)
                    .default(dataCatalogJoinCandidatesCreateBodyCandidatesItemTargetColumnNameDefault)
                    .describe(
                        'The target column that holds the join key. Required for target_kind table. Leave it empty for persons, which join on distinct_id.'
                    ),
                origin: zod
                    .enum(['orm', 'vendor_id', 'identify'])
                    .describe('\* `orm` - ORM relation\n\* `vendor_id` - Vendor id\n\* `identify` - Identify call')
                    .describe(
                        'Where the code states the join. orm: an ORM relation that the database does not enforce, such as ForeignKey(db_constraint=False) or a bare id column. vendor_id: a column that stores a third-party id, such as stripe_customer_id. identify: the column whose value the code passes to PostHog identify, which needs target_kind persons.\n\n\* `orm` - ORM relation\n\* `vendor_id` - Vendor id\n\* `identify` - Identify call'
                    ),
            })
        )
        .max(dataCatalogJoinCandidatesCreateBodyCandidatesMax)
        .describe(
            'Up to 200 joins that the code states. A join that is already stored for this source stays stored once.'
        ),
})

/**
 * Create a metric. When a live metric already holds the name, returns 409 unless overwrite is true, in which case the existing metric is refined with the fields sent.
 */
export const dataCatalogMetricsCreateBodyNameMax = 128

export const dataCatalogMetricsCreateBodyNameRegExp = new RegExp('^[A-Za-z][A-Za-z0-9_]\*$')
export const dataCatalogMetricsCreateBodyDisplayNameMax = 255

export const dataCatalogMetricsCreateBodyDescriptionMax = 300

export const dataCatalogMetricsCreateBodyUnitMax = 64

export const dataCatalogMetricsCreateBodySourceInsightShortIdMax = 12

export const dataCatalogMetricsCreateBodyAiModelMax = 128

export const dataCatalogMetricsCreateBodyOverwriteDefault = false

export const DataCatalogMetricsCreateBody = /* @__PURE__ */ zod
    .object({
        name: zod
            .string()
            .max(dataCatalogMetricsCreateBodyNameMax)
            .regex(dataCatalogMetricsCreateBodyNameRegExp)
            .describe(
                "Identifier-safe run handle, unique among the team's live metrics. Renaming or deleting a metric frees its name for reuse, and anything referencing the old name (SQL over information_schema.metrics, run URLs, links) stops resolving."
            ),
        display_name: zod
            .string()
            .max(dataCatalogMetricsCreateBodyDisplayNameMax)
            .optional()
            .describe('Human-friendly label. Mutable, unlike name.'),
        description: zod
            .string()
            .max(dataCatalogMetricsCreateBodyDescriptionMax)
            .describe(
                "What the number is, in 1-2 short sentences under 300 characters: its meaning and grain plus any inclusion or exclusion that changes it. Leave out source tables or views, lineage, column lists, and comparisons with other metrics. Never narrate the query - the definition carries the mechanics; put the query's design decisions in 'reasoning'."
            ),
        unit: zod
            .string()
            .max(dataCatalogMetricsCreateBodyUnitMax)
            .optional()
            .describe('Unit of the result, e.g. usd, percent, cents.'),
        owner: zod
            .email()
            .nullish()
            .describe(
                "Email of the human accountable for this metric, or null. Set it to the email of a member of this organization to reassign the metric, or to null to clear it. Changing the owner keeps the metric's approval."
            ),
        definition: zod
            .record(zod.string(), zod.unknown())
            .nullish()
            .describe('Machine-readable query. Omit for a name+description-only stub. Stored upgrade-canonical.'),
        source_insight_short_id: zod
            .string()
            .max(dataCatalogMetricsCreateBodySourceInsightShortIdMax)
            .nullish()
            .describe(
                "Create the metric from this insight's query (snapshotted server-side). Set to null to unlink. Mutually exclusive with definition."
            ),
        created_source: zod
            .enum(['user', 'ai_generated'])
            .describe('\* `user` - user\n\* `ai_generated` - ai_generated')
            .optional()
            .describe(
                "Whether a human ('user') or an agent ('ai_generated') authored this metric.\n\n\* `user` - user\n\* `ai_generated` - ai_generated"
            ),
        ai_model: zod
            .string()
            .max(dataCatalogMetricsCreateBodyAiModelMax)
            .optional()
            .describe('Model that generated the metric, if AI-authored.'),
        reasoning: zod
            .string()
            .optional()
            .describe(
                'Why the definition is shaped this way, in 1-3 short sentences. Name the main design decisions and trade-offs: the source table or view, a filter or exclusion, the grain, an approximation. Leave out the use case, who asked, run results, validation figures, and edit history.'
            ),
        overwrite: zod
            .boolean()
            .default(dataCatalogMetricsCreateBodyOverwriteDefault)
            .describe(
                "Replace the fields of the live metric that already holds this name. When false, a taken name returns 409 with code 'metric_name_taken' and the existing metric stays unchanged. Overwriting an approved metric with a changed name, description, unit, or definition resets it to 'proposed'."
            ),
    })
    .describe(
        'Create input. ``overwrite`` exists only here, because PATCH addresses an existing metric by its URL name.'
    )

/**
 * CRUD for catalog metrics, addressed by their ``name`` (e.g. /metrics/mrr/).
 */
export const dataCatalogMetricsUpdateBodyNameMax = 128

export const dataCatalogMetricsUpdateBodyNameRegExp = new RegExp('^[A-Za-z][A-Za-z0-9_]\*$')
export const dataCatalogMetricsUpdateBodyDisplayNameMax = 255

export const dataCatalogMetricsUpdateBodyDescriptionMax = 300

export const dataCatalogMetricsUpdateBodyUnitMax = 64

export const dataCatalogMetricsUpdateBodySourceInsightShortIdMax = 12

export const dataCatalogMetricsUpdateBodyAiModelMax = 128

export const DataCatalogMetricsUpdateBody = /* @__PURE__ */ zod.object({
    name: zod
        .string()
        .max(dataCatalogMetricsUpdateBodyNameMax)
        .regex(dataCatalogMetricsUpdateBodyNameRegExp)
        .describe(
            "Identifier-safe run handle, unique among the team's live metrics. Renaming or deleting a metric frees its name for reuse, and anything referencing the old name (SQL over information_schema.metrics, run URLs, links) stops resolving."
        ),
    display_name: zod
        .string()
        .max(dataCatalogMetricsUpdateBodyDisplayNameMax)
        .optional()
        .describe('Human-friendly label. Mutable, unlike name.'),
    description: zod
        .string()
        .max(dataCatalogMetricsUpdateBodyDescriptionMax)
        .describe(
            "What the number is, in 1-2 short sentences under 300 characters: its meaning and grain plus any inclusion or exclusion that changes it. Leave out source tables or views, lineage, column lists, and comparisons with other metrics. Never narrate the query - the definition carries the mechanics; put the query's design decisions in 'reasoning'."
        ),
    unit: zod
        .string()
        .max(dataCatalogMetricsUpdateBodyUnitMax)
        .optional()
        .describe('Unit of the result, e.g. usd, percent, cents.'),
    owner: zod
        .email()
        .nullish()
        .describe(
            "Email of the human accountable for this metric, or null. Set it to the email of a member of this organization to reassign the metric, or to null to clear it. Changing the owner keeps the metric's approval."
        ),
    definition: zod
        .record(zod.string(), zod.unknown())
        .nullish()
        .describe('Machine-readable query. Omit for a name+description-only stub. Stored upgrade-canonical.'),
    source_insight_short_id: zod
        .string()
        .max(dataCatalogMetricsUpdateBodySourceInsightShortIdMax)
        .nullish()
        .describe(
            "Create the metric from this insight's query (snapshotted server-side). Set to null to unlink. Mutually exclusive with definition."
        ),
    created_source: zod
        .enum(['user', 'ai_generated'])
        .describe('\* `user` - user\n\* `ai_generated` - ai_generated')
        .optional()
        .describe(
            "Whether a human ('user') or an agent ('ai_generated') authored this metric.\n\n\* `user` - user\n\* `ai_generated` - ai_generated"
        ),
    ai_model: zod
        .string()
        .max(dataCatalogMetricsUpdateBodyAiModelMax)
        .optional()
        .describe('Model that generated the metric, if AI-authored.'),
    reasoning: zod
        .string()
        .optional()
        .describe(
            'Why the definition is shaped this way, in 1-3 short sentences. Name the main design decisions and trade-offs: the source table or view, a filter or exclusion, the grain, an approximation. Leave out the use case, who asked, run results, validation figures, and edit history.'
        ),
})

/**
 * CRUD for catalog metrics, addressed by their ``name`` (e.g. /metrics/mrr/).
 */
export const dataCatalogMetricsPartialUpdateBodyNameMax = 128

export const dataCatalogMetricsPartialUpdateBodyNameRegExp = new RegExp('^[A-Za-z][A-Za-z0-9_]\*$')
export const dataCatalogMetricsPartialUpdateBodyDisplayNameMax = 255

export const dataCatalogMetricsPartialUpdateBodyDescriptionMax = 300

export const dataCatalogMetricsPartialUpdateBodyUnitMax = 64

export const dataCatalogMetricsPartialUpdateBodySourceInsightShortIdMax = 12

export const dataCatalogMetricsPartialUpdateBodyAiModelMax = 128

export const DataCatalogMetricsPartialUpdateBody = /* @__PURE__ */ zod.object({
    name: zod
        .string()
        .max(dataCatalogMetricsPartialUpdateBodyNameMax)
        .regex(dataCatalogMetricsPartialUpdateBodyNameRegExp)
        .optional()
        .describe(
            "Identifier-safe run handle, unique among the team's live metrics. Renaming or deleting a metric frees its name for reuse, and anything referencing the old name (SQL over information_schema.metrics, run URLs, links) stops resolving."
        ),
    display_name: zod
        .string()
        .max(dataCatalogMetricsPartialUpdateBodyDisplayNameMax)
        .optional()
        .describe('Human-friendly label. Mutable, unlike name.'),
    description: zod
        .string()
        .max(dataCatalogMetricsPartialUpdateBodyDescriptionMax)
        .optional()
        .describe(
            "What the number is, in 1-2 short sentences under 300 characters: its meaning and grain plus any inclusion or exclusion that changes it. Leave out source tables or views, lineage, column lists, and comparisons with other metrics. Never narrate the query - the definition carries the mechanics; put the query's design decisions in 'reasoning'."
        ),
    unit: zod
        .string()
        .max(dataCatalogMetricsPartialUpdateBodyUnitMax)
        .optional()
        .describe('Unit of the result, e.g. usd, percent, cents.'),
    owner: zod
        .email()
        .nullish()
        .describe(
            "Email of the human accountable for this metric, or null. Set it to the email of a member of this organization to reassign the metric, or to null to clear it. Changing the owner keeps the metric's approval."
        ),
    definition: zod
        .record(zod.string(), zod.unknown())
        .nullish()
        .describe('Machine-readable query. Omit for a name+description-only stub. Stored upgrade-canonical.'),
    source_insight_short_id: zod
        .string()
        .max(dataCatalogMetricsPartialUpdateBodySourceInsightShortIdMax)
        .nullish()
        .describe(
            "Create the metric from this insight's query (snapshotted server-side). Set to null to unlink. Mutually exclusive with definition."
        ),
    created_source: zod
        .enum(['user', 'ai_generated'])
        .describe('\* `user` - user\n\* `ai_generated` - ai_generated')
        .optional()
        .describe(
            "Whether a human ('user') or an agent ('ai_generated') authored this metric.\n\n\* `user` - user\n\* `ai_generated` - ai_generated"
        ),
    ai_model: zod
        .string()
        .max(dataCatalogMetricsPartialUpdateBodyAiModelMax)
        .optional()
        .describe('Model that generated the metric, if AI-authored.'),
    reasoning: zod
        .string()
        .optional()
        .describe(
            'Why the definition is shaped this way, in 1-3 short sentences. Name the main design decisions and trade-offs: the source table or view, a filter or exclusion, the grain, an approximation. Leave out the use case, who asked, run results, validation figures, and edit history.'
        ),
})

/**
 * Bless a metric as canonical. Returns 409 while the metric is drifted from its insight.
 */
export const DataCatalogMetricsApproveCreateBody = /* @__PURE__ */ zod
    .object({
        expected_updated_at: zod.iso
            .datetime({ offset: true })
            .optional()
            .describe(
                "The metric's `updated_at` as last seen by the approver. When the metric changed since then, the API returns 409 and leaves it proposed. Omit to approve the current version."
            ),
    })
    .describe('Input for approving one metric.')

/**
 * Execute the metric's definition and return the normalized result envelope.
 */
export const dataCatalogMetricsRunCreateBodyOffsetMin = 0

export const DataCatalogMetricsRunCreateBody = /* @__PURE__ */ zod
    .object({
        date_from: zod
            .string()
            .optional()
            .describe(
                "Override the start of the query window (e.g. '-7d'). A HogQLQuery metric accepts date overrides only when its {filters} applies the date range. There, a date_from replaces the stored window, so an omitted date_to means up to today. A date_to alone keeps the stored start."
            ),
        date_to: zod.string().optional().describe('Override the end of the query window.'),
        interval: zod
            .enum(['second', 'minute', 'hour', 'day', 'week', 'month', 'quarter', 'year'])
            .describe(
                '\* `second` - second\n\* `minute` - minute\n\* `hour` - hour\n\* `day` - day\n\* `week` - week\n\* `month` - month\n\* `quarter` - quarter\n\* `year` - year'
            )
            .optional()
            .describe(
                'Override the bucket interval. Rejected for HogQLQuery metrics.\n\n\* `second` - second\n\* `minute` - minute\n\* `hour` - hour\n\* `day` - day\n\* `week` - week\n\* `month` - month\n\* `quarter` - quarter\n\* `year` - year'
            ),
        offset: zod
            .number()
            .min(dataCatalogMetricsRunCreateBodyOffsetMin)
            .optional()
            .describe(
                'Rows to skip, to read the page after a run that returned has_more. Pass next_offset from that run. Only HogQLQuery metrics accept it. Runs made with a personal or project API key are rejected.'
            ),
        query_id: zod.string().optional().describe('Client-supplied id to correlate or cancel the run.'),
    })
    .describe('Optional run-time overrides. The whole body may be omitted; a metric runs by its URL name.')

/**
 * Give many metrics one owner, keeping their approvals. Unknown metrics are skipped.
 */
export const dataCatalogMetricsBulkChangeOwnerCreateBodyNamesItemMax = 128

export const dataCatalogMetricsBulkChangeOwnerCreateBodyNamesMax = 100

export const DataCatalogMetricsBulkChangeOwnerCreateBody = /* @__PURE__ */ zod
    .object({
        names: zod
            .array(zod.string().max(dataCatalogMetricsBulkChangeOwnerCreateBodyNamesItemMax))
            .min(1)
            .max(dataCatalogMetricsBulkChangeOwnerCreateBodyNamesMax)
            .describe('Names of the metrics to act on, at most 100. Duplicates are collapsed.'),
        owner: zod
            .email()
            .nullable()
            .describe(
                "Email of the member of this organization who becomes the owner of every named metric, or null to clear the owner. Changing the owner keeps each metric's approval."
            ),
    })
    .describe('Input for giving many metrics one owner.')

/**
 * Approve many metrics as canonical. Unknown, already-approved, and drifted metrics are skipped.
 */
export const dataCatalogMetricsBulkApproveCreateBodyNamesItemMax = 128

export const dataCatalogMetricsBulkApproveCreateBodyNamesMax = 100

export const DataCatalogMetricsBulkApproveCreateBody = /* @__PURE__ */ zod
    .object({
        names: zod
            .array(zod.string().max(dataCatalogMetricsBulkApproveCreateBodyNamesItemMax))
            .min(1)
            .max(dataCatalogMetricsBulkApproveCreateBodyNamesMax)
            .describe('Names of the metrics to act on, at most 100. Duplicates are collapsed.'),
    })
    .describe('Input for the bulk metric actions: the metric names to act on.')

/**
 * Delete many metrics, freeing their names for reuse. Unknown metrics are skipped.
 */
export const dataCatalogMetricsBulkDeleteCreateBodyNamesItemMax = 128

export const dataCatalogMetricsBulkDeleteCreateBodyNamesMax = 100

export const DataCatalogMetricsBulkDeleteCreateBody = /* @__PURE__ */ zod
    .object({
        names: zod
            .array(zod.string().max(dataCatalogMetricsBulkDeleteCreateBodyNamesItemMax))
            .min(1)
            .max(dataCatalogMetricsBulkDeleteCreateBodyNamesMax)
            .describe('Names of the metrics to act on, at most 100. Duplicates are collapsed.'),
    })
    .describe('Input for the bulk metric actions: the metric names to act on.')

/**
 * Reviewed join facts. Accepting one promotes it to a real DataWarehouseJoin; rejections persist.
 */
export const dataCatalogRelationshipProposalsCreateBodySourceTableNameMax = 400

export const dataCatalogRelationshipProposalsCreateBodySourceTableKeyMax = 400

export const dataCatalogRelationshipProposalsCreateBodyJoiningTableNameMax = 400

export const dataCatalogRelationshipProposalsCreateBodyJoiningTableKeyMax = 400

export const dataCatalogRelationshipProposalsCreateBodyFieldNameMax = 400

export const DataCatalogRelationshipProposalsCreateBody = /* @__PURE__ */ zod.object({
    source_table_name: zod
        .string()
        .max(dataCatalogRelationshipProposalsCreateBodySourceTableNameMax)
        .describe('Name of the table the join starts from.'),
    source_table_key: zod
        .string()
        .max(dataCatalogRelationshipProposalsCreateBodySourceTableKeyMax)
        .describe('HogQL key expression on the source table (casts allowed).'),
    joining_table_name: zod
        .string()
        .max(dataCatalogRelationshipProposalsCreateBodyJoiningTableNameMax)
        .describe('Name of the table being joined in.'),
    joining_table_key: zod
        .string()
        .max(dataCatalogRelationshipProposalsCreateBodyJoiningTableKeyMax)
        .describe('HogQL key expression on the joining table (casts allowed).'),
    field_name: zod
        .string()
        .max(dataCatalogRelationshipProposalsCreateBodyFieldNameMax)
        .describe('Accessor the join adds to the source table.'),
    configuration: zod.unknown().optional().describe('Extra join configuration, e.g. a field mapping.'),
    reasoning: zod.string().optional().describe('Why this join is proposed.'),
    evidence: zod.unknown().optional().describe('Sampling evidence: match rates, sample values.'),
})

/**
 * Reject the proposal. Persists forever so the pair is never re-proposed.
 */
export const DataCatalogRelationshipProposalsRejectCreateBody = /* @__PURE__ */ zod.object({
    rejection_reason: zod
        .string()
        .optional()
        .describe('Why the proposal is rejected. Persisted so it is never re-proposed.'),
})
