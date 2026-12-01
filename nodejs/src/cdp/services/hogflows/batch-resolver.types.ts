import { z } from 'zod'

import { parseJSON } from '~/common/utils/json-parse'

export const HOGFLOW_BATCH_RESOLVE_QUEUE = 'hogflow_batch_resolve' as const

export const MAX_RESOLVER_ATTEMPTS = 5

export const BatchResolverFailureReasonSchema = z.enum([
    'quota_limited',
    'missing_entity',
    'cohort_timeout',
    'realtime_cohort_unavailable',
    'audience_snapshot_timeout',
    'audience_query_failed',
    'fetch_failure',
])

export type BatchResolverFailureReason = z.infer<typeof BatchResolverFailureReasonSchema>

export const BatchResolverStateSchema = z.object({
    batchJobId: z.string().min(1),
    teamId: z.number().int(),
    hogFlowId: z.string().min(1),
    filters: z.object({
        audience_type: z.enum(['persons', 'accounts']).optional(),
        properties: z.array(z.record(z.string(), z.any())).optional(),
        filter_test_accounts: z.boolean().optional(),
        tag_names: z.array(z.string()).optional(),
        assignment_status: z.enum(['all', 'assigned', 'unassigned']).optional(),
        assigned_to_user_ids: z.array(z.number()).optional(),
        all_roles_unassigned: z.boolean().optional(),
    }),
    variables: z.record(z.string(), z.unknown()),
    groupTypeIndex: z.number().int().optional(),
    dedupeKey: z.enum(['email']).optional(),
    realtimeCohort: z
        .object({
            id: z.number().int(),
            teamId: z.number().int(),
            waitUntil: z.string().datetime().optional(),
        })
        .optional(),
    audienceSnapshot: z
        .object({
            waitUntil: z.string().datetime(),
            requested: z.boolean().optional(),
            ready: z.boolean().optional(),
        })
        .optional(),
    maxAudienceSize: z.number().int().nonnegative(),
    cursor: z.string().nullable(),
    totalEnqueued: z.number().int().nonnegative(),
    pagesProcessed: z.number().int().nonnegative(),
    attempts: z.number().int().nonnegative().default(0),
    startedAt: z.string(),
    pendingTerminal: z.enum(['completed', 'failed']).optional(),
    terminalReason: BatchResolverFailureReasonSchema.optional(),
})

export type BatchResolverState = z.infer<typeof BatchResolverStateSchema>

export function serializeResolverState(state: BatchResolverState): Buffer {
    return Buffer.from(JSON.stringify(state))
}

export function deserializeResolverState(buf: Buffer | null): BatchResolverState {
    if (!buf) {
        throw new Error('Resolver job is missing state')
    }
    const parsed: unknown = parseJSON(buf.toString('utf-8'))
    return BatchResolverStateSchema.parse(parsed)
}
