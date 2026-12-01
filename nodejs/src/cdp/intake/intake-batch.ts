import { DateTime } from 'luxon'
import { Message } from 'node-rdkafka'
import { Counter, Histogram } from 'prom-client'

import { logger } from '~/common/utils/logger'
import { retryIfRetriable } from '~/common/utils/retries'

import { HogFlow } from '../schema/hogflow'
import type { CyclotronV2Manager } from '../services/cyclotron-v2'
import { SerializedJobState, StateOpener, openSealedState } from '../services/cyclotron-v2/job-codec'
import { IDEMPOTENCY_KEY_TTL_MS } from '../services/cyclotron-v2/manager'
import { CyclotronV2IdempotentOutcome } from '../services/cyclotron-v2/types'
import { CdpDeadLetterService, DeadLetterCircuitBreakerError } from '../services/dead-letter/cdp-dead-letter.service'
import { EMAIL_QUEUE_PRIORITY, cdpEmailQueuedTotal } from '../services/messaging/email-priority'
import { EmailStatusService, messageCreatedAtOf } from '../services/messaging/email-status.service'
import { HogInvocationResultsService } from '../services/monitoring/hog-invocation-results.service'
import { CyclotronJobInvocation, CyclotronJobQueueKind, HogFlowInvocationContext } from '../types'
import {
    IntakeDeadLetterReason,
    IntakeMessage,
    RunKind,
    claimFingerprint,
    decodeIntakeMessage,
    intakeJobInit,
} from './message'

const claimsCounter = new Counter({
    name: 'cdp_intake_claims_total',
    help: 'Intake runs by claim outcome: created inserted the job, replayed found the run already claimed (a redelivery, a duplicate in the batch, or a run the route claimed), mismatch found its key claimed by a different request, shadow_expired skipped a shadow copy too old to trust its claim.',
    labelNames: ['kind', 'outcome'] as const,
})

const deadLettersCounter = new Counter({
    name: 'cdp_intake_dead_letters_total',
    help: 'Intake messages that can never insert, parked on the intake dead-letter topic, by reason.',
    labelNames: ['kind', 'reason'] as const,
})

const claimErrorsCounter = new Counter({
    name: 'cdp_intake_claim_errors_total',
    help: 'Intake claims that hit a cyclotron Postgres error. The claim retries until its time runs out, then the batch fails.',
    labelNames: ['kind'] as const,
})

const claimDelayMs = new Histogram({
    name: 'cdp_intake_claim_delay_ms',
    help: 'Time from the route producing an async intake run to its first claim committing, by kind.',
    labelNames: ['kind'] as const,
    buckets: [50, 100, 250, 500, 1_000, 2_500, 5_000, 10_000, 30_000, 60_000, 300_000],
})

const breakerTripsCounter = new Counter({
    name: 'cdp_intake_breaker_trips_total',
    help: 'Intake batches failed instead of dead-lettered, because too much of the batch could not parse.',
    labelNames: ['kind'] as const,
})

export type IntakeBatchServices = {
    cyclotron: Pick<CyclotronV2Manager, 'createJobsIdempotently'>
    deadLetters: Pick<CdpDeadLetterService, 'recordMessageFailure' | 'produceForBatch'>
    invocationResults: Pick<
        HogInvocationResultsService,
        'prepareLifecycleRow' | 'queuePreparedRow' | 'handOffQueuedRows'
    >
    emailStatus: Pick<EmailStatusService, 'queue' | 'flush'>
    stateOpener: StateOpener
}

export type IntakeBatchOptions = {
    kind: RunKind
    claimRetry: { initialDelayMs: number; maxElapsedMs: number }
}

type IntakeRun = {
    message: IntakeMessage
    invocation: CyclotronJobInvocation & { hogFlow: HogFlow }
    producedAt: number | undefined
}

export const SHADOW_COPY_MAX_AGE_MS = IDEMPOTENCY_KEY_TTL_MS - 4 * 60 * 60 * 1000

export async function insertIntakeBatch(
    messages: Message[],
    services: IntakeBatchServices,
    options: IntakeBatchOptions
): Promise<void> {
    const { runs: parsed, unparseable } = parse(messages)
    const runs = firstOfEachRun(parsed, options.kind).filter((run) => !isExpiredShadowCopy(run, options.kind))

    await claimRuns(runs, services, options)
    const { produced } = await services.invocationResults.handOffQueuedRows()
    await Promise.all([produced, services.emailStatus.flush()])

    unparseable.forEach(({ source, reason }) => deadLetter(source, reason, services.deadLetters, options.kind))
    try {
        await services.deadLetters.produceForBatch(messages)
    } catch (error) {
        if (error instanceof DeadLetterCircuitBreakerError) {
            breakerTripsCounter.labels({ kind: options.kind }).inc()
        }
        throw error
    }
}

function parse(messages: Message[]): {
    runs: IntakeRun[]
    unparseable: { source: Message; reason: IntakeDeadLetterReason }[]
} {
    const runs: IntakeRun[] = []
    const unparseable: { source: Message; reason: IntakeDeadLetterReason }[] = []
    for (const source of messages) {
        const decoded = decodeIntakeMessage(source.value)
        if (decoded.status === 'decoded') {
            runs.push({
                message: decoded.message,
                invocation: intakeInvocation(decoded.message),
                producedAt: source.timestamp,
            })
        } else {
            unparseable.push({ source, reason: decoded.reason })
        }
    }
    return { runs, unparseable }
}

function deadLetter(
    source: Message,
    reason: IntakeDeadLetterReason,
    deadLetters: IntakeBatchServices['deadLetters'],
    kind: RunKind
): void {
    if (!deadLetters.recordMessageFailure(source, { step: 'parse', error: reason })) {
        throw new Error(
            `Intake message at ${source.topic}[${source.partition}]@${source.offset} is ${reason} and ` +
                'dead letters are off, so the batch fails rather than skip it'
        )
    }
    deadLettersCounter.labels({ kind, reason }).inc()
    logger.warn('[CdpIntake] Dead-lettered an intake message that can never insert', {
        kind,
        topic: source.topic,
        partition: source.partition,
        offset: source.offset,
        reason,
    })
}

function isExpiredShadowCopy(run: IntakeRun, kind: RunKind): boolean {
    if (!run.message.shadow || run.producedAt === undefined || Date.now() - run.producedAt <= SHADOW_COPY_MAX_AGE_MS) {
        return false
    }
    claimsCounter.labels({ kind, outcome: 'shadow_expired' }).inc()
    return true
}

function firstOfEachRun(runs: IntakeRun[], kind: RunKind): IntakeRun[] {
    const seen = new Set<string>()
    return runs.filter((run) => {
        const id = run.message.job.id.toLowerCase()
        if (seen.has(id)) {
            claimsCounter.labels({ kind, outcome: 'replayed' }).inc()
            return false
        }
        seen.add(id)
        return true
    })
}

async function claimRuns(runs: IntakeRun[], services: IntakeBatchServices, options: IntakeBatchOptions): Promise<void> {
    if (runs.length === 0) {
        return
    }
    const runningRows = runs.map((run) => services.invocationResults.prepareLifecycleRow(run.invocation, 'running'))
    const outcomes = await claimWithRetry(
        runs.map((run) => ({
            job: intakeJobInit(run.message),
            fingerprint: claimFingerprint(run.message.job.id, run.message.fingerprint),
            reply: run.message.reply,
        })),
        services.cyclotron,
        options
    )

    const claimedAt = Date.now()
    runs.forEach((run, i) => {
        claimsCounter.labels({ kind: options.kind, outcome: outcomes[i] }).inc()
        if (!run.message.shadow && outcomes[i] === 'created' && run.producedAt !== undefined) {
            claimDelayMs.labels({ kind: options.kind }).observe(claimedAt - run.producedAt)
        }
        if (outcomes[i] === 'created') {
            services.invocationResults.queuePreparedRow(runningRows[i])
            if (run.message.kind === 'transactional-email') {
                queueSend(run, services)
            }
        } else if (outcomes[i] === 'mismatch') {
            logger.warn('[CdpIntake] An idempotency key was reused for a different request', {
                kind: options.kind,
                team_id: run.message.teamId,
                run_id: run.message.job.id,
            })
        }
    })
}

function claimWithRetry(
    inputs: Parameters<IntakeBatchServices['cyclotron']['createJobsIdempotently']>[0],
    cyclotron: IntakeBatchServices['cyclotron'],
    { kind, claimRetry }: IntakeBatchOptions
): Promise<CyclotronV2IdempotentOutcome[]> {
    return retryIfRetriable(
        () =>
            cyclotron.createJobsIdempotently(inputs).catch((error: unknown) => {
                claimErrorsCounter.labels({ kind }).inc()
                logger.warn('[CdpIntake] An intake claim hit a cyclotron Postgres error', {
                    kind,
                    runs: inputs.length,
                    error: error instanceof Error ? error.message : String(error),
                })
                throw error
            }),
        {
            tries: Number.POSITIVE_INFINITY,
            sleepMs: claimRetry.initialDelayMs,
            softDeadlineMs: claimRetry.maxElapsedMs,
        }
    )
}

function queueSend({ message }: IntakeRun, { emailStatus, stateOpener }: IntakeBatchServices): void {
    const priorityClass = message.job.priority === EMAIL_QUEUE_PRIORITY.bulk ? 'bulk' : 'fast'
    cdpEmailQueuedTotal.labels(priorityClass).inc()
    const state = message.job.state?.state as Partial<HogFlowInvocationContext> | null
    const opened = message.job.state?.sealed
        ? openSealedState(
              structuredClone(message.job.state) as SerializedJobState,
              { id: message.job.id, teamId: message.teamId },
              stateOpener
          )
        : null
    const recipient = (opened?.state ?? state)?.event?.properties?.to
    emailStatus.queue({
        teamId: message.teamId,
        messageId: message.job.id,
        status: state?.scheduledAt ? 'scheduled' : 'queued',
        recipient: typeof recipient === 'string' ? recipient : undefined,
        functionId: message.job.functionId ?? undefined,
        scheduledAt: state?.scheduledAt ? new Date(state.scheduledAt) : undefined,
        statusAt: state?.statusAt ? new Date(state.statusAt) : undefined,
        messageCreatedAt: messageCreatedAtOf(state?.event),
    })
}

function intakeInvocation(message: IntakeMessage): IntakeRun['invocation'] {
    const functionId = message.job.functionId ?? ''
    return {
        id: message.job.id,
        teamId: message.teamId,
        functionId,
        parentRunId: message.job.parentRunId,
        state: message.job.state?.state ?? null,
        queue: message.job.queueName as CyclotronJobQueueKind,
        queuePriority: message.job.priority,
        queueScheduledAt: DateTime.fromISO(message.job.scheduled, { zone: 'utc' }),
        hogFlow: { id: functionId } as HogFlow,
    }
}
