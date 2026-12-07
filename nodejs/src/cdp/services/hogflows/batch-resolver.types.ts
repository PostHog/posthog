import { z } from 'zod'

import { parseJSON } from '~/common/utils/json-parse'

// Plain FIFO; resolver self-requeues per page so concurrent batches rotate naturally.
export const HOGFLOW_BATCH_RESOLVE_QUEUE = 'hogflow_batch_resolve' as const

// Caps how many times a single resolver job may retry a transient failure
// (audience fetch or terminal status PUT). Once exhausted in the fetch path
// the resolver flips to `pendingTerminal: 'failed'` so the Django row reaches
// a terminal state; in the terminal-write path the cyclotron job itself
// fails so the janitor can clean it up.
export const MAX_RESOLVER_ATTEMPTS = 5

// Why a run reached a terminal failure. The failure and the terminal write happen on separate
// dequeues, so the reason travels in state to reach the metric that alerting reads.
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

// Zod-validated on every dequeue so a job written by an older deploy fails
// cleanly at the boundary instead of crashing later in the page logic.
export const BatchResolverStateSchema = z.object({
    batchJobId: z.string().min(1),
    teamId: z.number().int(),
    hogFlowId: z.string().min(1),
    filters: z.object({
        // 'accounts' switches the resolver to page customer analytics accounts
        // (external ids) instead of persons. Frozen here like the rest of the
        // audience so a mid-run trigger edit can't change what a page fans out to.
        audience_type: z.enum(['persons', 'accounts']).optional(),
        // Each property entry is an arbitrary record — keep loose so resolver
        // replays survive new filter-property fields the worker doesn't read.
        properties: z.array(z.record(z.string(), z.any())).optional(),
        filter_test_accounts: z.boolean().optional(),
        tag_names: z.array(z.string()).optional(),
        assignment_status: z.enum(['all', 'assigned', 'unassigned']).optional(),
        assigned_to_user_ids: z.array(z.number()).optional(),
        all_roles_unassigned: z.boolean().optional(),
    }),
    variables: z.record(z.string(), z.unknown()),
    groupTypeIndex: z.number().int().optional(),
    // When set, the Django audience query collapses persons sharing the same
    // normalized email so an address receives the batch send only once. Decided
    // once at enqueue time (flows containing an email action) and frozen here so
    // mid-run flow edits can't flip dedup semantics between pages. Optional so
    // jobs written by older deploys keep parsing (they run un-deduped).
    dedupeKey: z.enum(['email']).optional(),
    // Set by Django when the audience is exactly one realtime cohort. The resolver then pages that
    // cohort's members from the realtime pipeline's Postgres table instead of the Django audience
    // query. `teamId` is the cohort's own team, which owns its membership rows.
    realtimeCohort: z
        .object({
            id: z.number().int(),
            teamId: z.number().int(),
            // Set while the cohort is still calculating: the job stays parked until Django resumes it
            // once the cohort is ready, or fails at this instant if that never happens.
            waitUntil: z.string().datetime().optional(),
        })
        .optional(),
    // Set by Django when the run resolves its whole audience once before paging; `waitUntil` is when a
    // resolution that never finished fails the run.
    audienceSnapshot: z
        .object({
            waitUntil: z.string().datetime(),
            // Set once Django has accepted the request, so a poll is not counted as a fresh start.
            requested: z.boolean().optional(),
            ready: z.boolean().optional(),
        })
        .optional(),
    abTest: z
        .object({
            // `split` pages every member with its arm. `pilot` pages control and test, reports the pilot sent while
            // `parking`, waits `parked` for Django's decision, then pages the held members with `releaseArm`.
            mode: z.enum(['split', 'pilot']),
            flagKey: z.string().min(1),
            phase: z.enum(['pilot', 'parking', 'parked', 'release']).optional(),
            releaseArm: z.enum(['control', 'test']).optional(),
        })
        .optional(),
    maxAudienceSize: z.number().int().nonnegative(),
    cursor: z.string().nullable(),
    totalEnqueued: z.number().int().nonnegative(),
    pagesProcessed: z.number().int().nonnegative(),
    // Resets to 0 on each successful page transition. Increments on every
    // retry path (fetch failure, terminal write failure). Old job rows
    // without this field default to 0 via the zod parse.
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
