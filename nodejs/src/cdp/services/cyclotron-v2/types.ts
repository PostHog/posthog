import { DateTime } from 'luxon'
import { z } from 'zod'

import type { BatchResolverResumeOutcome } from '~/cdp/services/hogflows/batch-resolver-resume'
import { StepResume, StepResumeOutcome } from '~/cdp/services/hogflows/step-resume.service'

import type { JobRow } from './job-codec'

export type CyclotronV2JobStatus = 'available' | 'running' | 'completed' | 'failed' | 'canceled'

export const CYCLOTRON_COUNTER_MAX = 32767

export const CYCLOTRON_TRANSITION_CHURN_THRESHOLD = 20000
export const CYCLOTRON_TRANSITION_CHURN_RATE_PER_HOUR = 600

export type CyclotronV2PoolConfig = {
    dbUrl: string
    maxConnections?: number
    idleTimeoutMs?: number
    statementTimeoutMs?: number
    connectionTimeoutMs?: number
}

export const CyclotronV2JobInitSchema = z.object({
    id: z.string().min(1).optional(),
    teamId: z.number().int(),
    functionId: z.string().min(1).nullish(),
    queueName: z.string().min(1),
    priority: z.number().int().optional(),
    scheduled: z.date().optional(),
    parentRunId: z.string().nullish(),
    state: z.instanceof(Buffer).nullish(),
    distinctId: z.string().nullish(),
    personId: z.string().nullish(),
    actionId: z.string().nullish(),
    overwriteExisting: z.boolean().optional(),
})

export type CyclotronV2JobInit = z.infer<typeof CyclotronV2JobInitSchema>

export type CyclotronV2IdempotentJobInit = {
    job: CyclotronV2JobInit & { id: string }
    fingerprint: string
    reply?: Record<string, unknown>
}

export type CyclotronV2IdempotencyKey = { fingerprint: string; reply: Record<string, unknown> | null }

export type CyclotronV2IdempotentOutcome = 'created' | 'replayed' | 'mismatch'

export type PendingWakeEntry = {
    kind: 'match' | 'recheck'
    at: string
    eventName?: string
    eventUuid?: string
    eventTimestamp?: string
    next?: Pick<PendingWakeEntry, 'eventName' | 'eventUuid' | 'eventTimestamp'> | null
}
export type PendingWake = Record<string, PendingWakeEntry>

export type CyclotronV2IdempotentClaim = { outcome: CyclotronV2IdempotentOutcome; storedFingerprint?: string }

export const CyclotronV2RescheduleOptionsSchema = z.object({
    scheduledAt: z.date().optional(),
    state: z.instanceof(Buffer).nullish(),
    distinctId: z.string().nullish(),
    personId: z.string().nullish(),
    actionId: z.string().nullish(),
    wakeOnPendingWake: z.boolean().optional(),
    queueName: z.string().optional(),
    priority: z.number().int().optional(),
})

export type CyclotronV2RescheduleOptions = z.infer<typeof CyclotronV2RescheduleOptionsSchema>

export interface CyclotronV2BulkCreateAndCheckInInput {
    newJobs: CyclotronV2JobInit[]
    selfDisposition:
        | { kind: 'reschedule'; scheduledAt?: Date; state?: Buffer | null }
        | { kind: 'ack' }
        | { kind: 'fail' }
}

export interface CyclotronV2DequeuedJob {
    readonly id: string
    readonly lockId: string
    readonly teamId: number
    readonly functionId: string | null
    readonly queueName: string
    readonly priority: number
    readonly scheduled: DateTime
    readonly created: DateTime
    readonly parentRunId: string | null
    readonly transitionCount: number
    readonly state: Buffer | null
    readonly distinctId: string | null
    readonly personId: string | null
    readonly actionId: string | null
    readonly cancelRequestedAt: DateTime | null
    readonly pendingWake: PendingWake | null

    ack(): Promise<void>
    fail(): Promise<void>
    reschedule(options?: CyclotronV2RescheduleOptions): Promise<void>
    defer(options: { scheduledAt: Date; state?: Buffer }): Promise<void>
    cancel(): Promise<void>
    heartbeat(): Promise<void>
    stillOwned(): Promise<boolean>
    bulkCreateAndCheckIn(
        input: CyclotronV2BulkCreateAndCheckInInput
    ): Promise<{ newJobIds: string[]; cancelRequested?: boolean }>
}

export type CyclotronV2QueueRoles = {
    emailQueues: readonly string[]
    fairDequeueQueues: readonly string[]
}

export type CyclotronV2ManagerConfig = CyclotronV2QueueRoles & {
    pool: CyclotronV2PoolConfig
    depthLimit?: number
    depthCheckIntervalMs?: number
    backgroundDepthCheck?: boolean
    idempotencyKeyLookupTimeoutMs?: number
    rescheduleFloorSeconds?: number
    rescheduleWakeRatePerSecond?: number
    rescheduleMinWindowSeconds?: number
    rescheduleMaxWindowSeconds?: number
    rescheduleChunkSize?: number
    rescheduleMaxChunksPerCall?: number
    rescheduleChunkSleepMs?: number
}

export type CyclotronV2RescheduleParkedOptions = {
    teamId: number
    functionId: string
    actionIds: string[]
    sweepFloor?: Date
    sweepUntil?: Date
}

export type CyclotronV2RescheduleParkedResult = {
    swept: number
    remaining: number
    done: boolean
    sweepFloor: Date
    sweepUntil: Date
}

export type CyclotronV2CancelJobsOptions = {
    teamId: number
    functionId: string
    jobIds?: string[]
    all?: boolean
    parentRunId?: string
    excludeQueueNames?: string[]
}

export type CyclotronV2CancelJobsResult = {
    marked: number
    remaining: number
    done: boolean
}

export type CyclotronV2CancelUnclaimedResult =
    | { outcome: 'canceled'; job: JobRow }
    | { outcome: 'already_canceled'; job: JobRow | null }
    | { outcome: 'claimed' | 'not_found' }

export type CyclotronV2RescheduleUnclaimedResult =
    | { outcome: 'rescheduled'; job: JobRow; rescheduledAt: Date }
    | { outcome: 'canceled' | 'claimed' | 'not_found' | 'too_far' }

export interface CyclotronV2InFlightCounts {
    count: number
    byAction: Record<string, number>
    positionUnknown: number
}

export interface CyclotronV2JobProducer {
    createJob(input: CyclotronV2JobInit): Promise<string>
    countInFlightJobs(teamId: number, functionId: string): Promise<CyclotronV2InFlightCounts>
    rescheduleParkedJobs(options: CyclotronV2RescheduleParkedOptions): Promise<CyclotronV2RescheduleParkedResult>
    cancelJobs(options: CyclotronV2CancelJobsOptions): Promise<CyclotronV2CancelJobsResult>
    cancelUnclaimed(teamId: number, id: string): Promise<CyclotronV2CancelUnclaimedResult>
    rescheduleUnclaimed(
        teamId: number,
        id: string,
        scheduled: Date,
        options?: { maxAheadOfCreatedMs?: number }
    ): Promise<CyclotronV2RescheduleUnclaimedResult>
    resumeParkedSteps(teamId: number, resumes: StepResume[]): Promise<Map<string, StepResumeOutcome>>
    resumeParkedBatchResolver(options: {
        teamId: number
        functionId: string
        batchJobId: string
    }): Promise<BatchResolverResumeOutcome>
    disconnect(): Promise<void>
}

export type CyclotronV2BatchLimit = { limit: number; sleepMs?: number }

export type CyclotronV2WorkerConfig = Pick<CyclotronV2QueueRoles, 'fairDequeueQueues'> & {
    pool: CyclotronV2PoolConfig
    queueName: string
    batchMaxSize?: number
    pollDelayMs?: number
    pollDelayMaxMs?: number
    heartbeatTimeoutMs?: number
    releaseWriteHeartbeatLimitMs?: number
    releaseWriteRetry?: boolean
    includeEmptyBatches?: boolean
    boundedPolls?: boolean
    ownershipReadTimeoutMs?: number
    boundedFairDequeue?: boolean
}

export type CyclotronV2JanitorConfig = {
    pool: CyclotronV2PoolConfig
    cleanupBatchSize?: number
    cleanupIntervalMs?: number
    stallTimeoutMs?: number
    maxTouchCount?: number
    cleanupGraceMs?: number
    poisonRecoveryEnabled?: boolean
    stallBackoffBaseMs?: number
    stallBackoffMaxMs?: number
}

export type CyclotronV2CleanupResult = {
    deleted: number
    stalled: number
    poisoned: number
    poisonedIds: string[]
    depths: Map<string, number>
}
