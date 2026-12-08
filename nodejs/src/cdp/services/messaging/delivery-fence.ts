import { Counter } from 'prom-client'

import { logger } from '~/common/utils/logger'
import type { ValueMatcher } from '~/types'

import { CyclotronInvocationQueueParametersEmailType } from '../../schema/cyclotron'
import { CyclotronJobInvocationHogFunction } from '../../types'
import { DeliveryAttempt, DeliveryCarry, DeliveryResult, MessageDelivery } from './message-delivery'
import { deliveryKeyOf } from './message-id'
import { SesSendOutcome } from './ses-transport'

type DeliveryFenceMode = 'off' | 'shadow' | 'enforce'

type DeliveryFenceTeams = { shadowTeams?: string; enforceTeams?: string }

export type FencedAttempt = { deliveryKey: string; attemptToken: string; deadline: AbortSignal | null }

// The progress an earlier try of the job stored, and the email as the job carries it, which retries re-attach unchanged.
export type DeliveryInput = { stored: unknown; email: CyclotronInvocationQueueParametersEmailType }

type FencedProviderCall = (attempt: FencedAttempt | null) => Promise<SesSendOutcome>

type DeliveryProgress = DeliveryCarry & { deliveryKey: string; retries: number }

type FencedSend =
    | { kind: 'outcome'; outcome: SesSendOutcome; progress?: DeliveryProgress }
    | { kind: 'already_sent'; providerMessageId: string | null }

const MAX_DELIVERY_RETRIES = 10

const TEAM_ID = /^[1-9][0-9]*$/

const deliveryFenceTotal = new Counter({
    name: 'cdp_email_delivery_fence_total',
    help: 'Email sends that went through the delivery record, by mode (shadow or enforce) and result. In shadow mode every result other than attempted_* and skipped_files is a send that enforce mode would have held back or stopped. claim_failed is a record failure, error is a throw from the record or the send, and skipped_files is a shadow send with files that skipped the record so it keeps its whole attachment deadline.',
    labelNames: ['mode', 'result'],
})

const progressByError = new WeakMap<object, DeliveryProgress>()

export class DeliveryHeldError extends Error {
    constructor(
        message: string,
        public readonly retryAt: Date | null,
        progress: DeliveryProgress
    ) {
        super(message)
        this.name = 'DeliveryHeldError'
        progressByError.set(this, progress)
    }
}

class DeliveryStoppedError extends Error {
    constructor(message: string) {
        super(message)
        this.name = 'DeliveryStoppedError'
    }
}

export function deliveryProgressOf(error: unknown): DeliveryProgress | undefined {
    return typeof error === 'object' && error !== null ? progressByError.get(error) : undefined
}

export function withDeliveryProgress(error: unknown, progress: DeliveryProgress | undefined): unknown {
    if (progress && typeof error === 'object' && error !== null) {
        progressByError.set(error, progress)
    }
    return error
}

function parseDeliveryFenceTeams(name: string, value: string | undefined): ValueMatcher<number> | null {
    const list = (value ?? '').trim()
    if (!list) {
        return null
    }
    if (list === '*') {
        return () => true
    }
    const entries = list.split(',').map((entry) => entry.trim())
    const invalid = entries.find((entry) => !TEAM_ID.test(entry) || !Number.isSafeInteger(Number(entry)))
    if (invalid !== undefined) {
        throw new Error(`${name} must be "*" or a comma-separated list of team ids, and "${invalid}" is not a team id`)
    }
    const teams = new Set(entries.map(Number))
    return (teamId) => teams.has(teamId)
}

const isTokenList = (value: unknown): value is string[] =>
    Array.isArray(value) && value.every((token) => typeof token === 'string')

function progressFor(stored: unknown, deliveryKey: string): DeliveryProgress {
    const fresh: DeliveryProgress = { deliveryKey, retries: 0, uncalledTokens: [], unsentTokens: [] }
    if (stored === undefined || stored === null) {
        return fresh
    }
    const { deliveryKey: storedKey, retries, uncalledTokens, unsentTokens } = stored as Record<string, unknown>
    if (
        typeof storedKey !== 'string' ||
        !Number.isSafeInteger(retries) ||
        !isTokenList(uncalledTokens) ||
        !isTokenList(unsentTokens)
    ) {
        throw new Error('The stored email delivery progress of this job is malformed, so the email was not sent')
    }
    return storedKey === deliveryKey ? { deliveryKey, retries: retries as number, uncalledTokens, unsentTokens } : fresh
}

function resultLabelOf(result: DeliveryResult): string {
    switch (result.kind) {
        case 'attempted':
            return `attempted_${result.outcome.kind}`
        case 'already_sent':
            return 'already_sent'
        case 'already_settled':
            return `already_settled_${result.state}`
        case 'not_attempted':
            return result.reason
    }
}

const STOPPED_WITHOUT_A_SEND: Record<'attempt_cap' | 'retries_exhausted' | 'team_mismatch', string> = {
    attempt_cap: 'This email reached its limit of send attempts, so it was not sent again',
    retries_exhausted: 'This email could not record its earlier send attempts, so it was not sent again',
    team_mismatch: 'Another project holds the delivery record of this email, so it was not sent',
}

export class DeliveryFence {
    private readonly shadowTeams: ValueMatcher<number> | null
    private readonly enforceTeams: ValueMatcher<number> | null

    constructor(
        private readonly delivery: Pick<MessageDelivery, 'deliverOnce'> | null,
        teams: DeliveryFenceTeams
    ) {
        this.shadowTeams = parseDeliveryFenceTeams('CDP_EMAIL_DELIVERY_SHADOW_TEAMS', teams.shadowTeams)
        this.enforceTeams = parseDeliveryFenceTeams('CDP_EMAIL_DELIVERY_ENFORCE_TEAMS', teams.enforceTeams)
        if ((this.shadowTeams || this.enforceTeams) && !delivery) {
            throw new Error('An email delivery team list is set, but no email delivery record is configured')
        }
    }

    modeFor(teamId: number, isTest: boolean): DeliveryFenceMode {
        if (isTest) {
            return 'off'
        }
        if (this.enforceTeams?.(teamId)) {
            return 'enforce'
        }
        return this.shadowTeams?.(teamId) ? 'shadow' : 'off'
    }

    async send(
        invocation: CyclotronJobInvocationHogFunction,
        { stored, email }: DeliveryInput,
        { isTest, withFiles }: { isTest: boolean; withFiles: boolean },
        call: FencedProviderCall
    ): Promise<FencedSend> {
        const mode = this.modeFor(invocation.teamId, isTest)
        if (mode === 'off' || !this.delivery) {
            return { kind: 'outcome', outcome: await call(null) }
        }
        if (mode === 'shadow' && withFiles) {
            deliveryFenceTotal.inc({ mode, result: 'skipped_files' })
            return { kind: 'outcome', outcome: await call(null) }
        }
        const attempt: DeliveryAttempt = {
            messageId: deliveryKeyOf(invocation, email),
            teamId: invocation.teamId,
            job: jobOf(invocation),
            rerun: (invocation.state.rerunAttempts ?? 0) > 0,
        }
        return mode === 'shadow'
            ? this.shadow(this.delivery, invocation, attempt, call)
            : this.enforce(this.delivery, invocation, attempt, stored, call)
    }

    private async shadow(
        delivery: Pick<MessageDelivery, 'deliverOnce'>,
        invocation: CyclotronJobInvocationHogFunction,
        attempt: DeliveryAttempt,
        call: FencedProviderCall
    ): Promise<FencedSend> {
        let called = false
        let sent: SesSendOutcome | undefined
        let result: DeliveryResult
        try {
            result = await delivery.deliverOnce(attempt, async (_deadline, attemptToken) => {
                called = true
                sent = await call({ deliveryKey: attempt.messageId, attemptToken, deadline: null })
                return sent
            })
        } catch (error) {
            deliveryFenceTotal.inc({ mode: 'shadow', result: 'error' })
            if (called) {
                throw error
            }
            logResult('error', 'shadow', invocation, attempt.messageId, 'error', error)
            return { kind: 'outcome', outcome: await call(null) }
        }
        const label = resultLabelOf(result)
        deliveryFenceTotal.inc({ mode: 'shadow', result: label })
        if (sent) {
            return { kind: 'outcome', outcome: sent }
        }
        logResult('warn', 'shadow', invocation, attempt.messageId, label)
        return { kind: 'outcome', outcome: await call(null) }
    }

    private async enforce(
        delivery: Pick<MessageDelivery, 'deliverOnce'>,
        invocation: CyclotronJobInvocationHogFunction,
        attempt: DeliveryAttempt,
        storedProgress: unknown,
        call: FencedProviderCall
    ): Promise<FencedSend> {
        const progress = progressFor(storedProgress, attempt.messageId)
        const result = await delivery.deliverOnce(
            { ...attempt, carry: { uncalledTokens: progress.uncalledTokens, unsentTokens: progress.unsentTokens } },
            (deadline, attemptToken) => call({ deliveryKey: attempt.messageId, attemptToken, deadline })
        )
        const label = resultLabelOf(result)
        deliveryFenceTotal.inc({ mode: 'enforce', result: label })
        if (result.kind !== 'attempted') {
            logResult(result.kind === 'already_sent' ? 'info' : 'warn', 'enforce', invocation, attempt.messageId, label)
        }
        switch (result.kind) {
            case 'attempted': {
                const carry = result.carry ?? { uncalledTokens: [], unsentTokens: [] }
                return { kind: 'outcome', outcome: result.outcome, progress: { ...progress, ...carry } }
            }
            case 'already_sent':
                return { kind: 'already_sent', providerMessageId: result.providerMessageId }
            case 'already_settled':
                throw new DeliveryStoppedError(
                    result.state === 'failed'
                        ? `SES refused this email on an earlier attempt${result.reason ? ` (${result.reason})` : ''}, so it is not sent again`
                        : 'SES may have sent this email on an earlier attempt, so it is not sent again'
                )
            case 'not_attempted':
                switch (result.reason) {
                    case 'in_flight':
                        return this.held(
                            progress,
                            progress,
                            'Another attempt of this email is still running',
                            result.retryAt
                        )
                    case 'claim_failed':
                        return this.held(
                            progress,
                            { ...progress, ...result.carry },
                            'Could not record this email send attempt, so the email was not sent this time',
                            null
                        )
                    case 'job_lost':
                        return this.held(progress, progress, 'This worker no longer holds the job of this email', null)
                    default:
                        throw new DeliveryStoppedError(STOPPED_WITHOUT_A_SEND[result.reason])
                }
        }
    }

    private held(before: DeliveryProgress, after: DeliveryProgress, why: string, retryAt: Date | null): never {
        if (before.retries >= MAX_DELIVERY_RETRIES) {
            throw new DeliveryStoppedError(`${why}, and it ran out of retries, so it was not sent`)
        }
        throw new DeliveryHeldError(`${why}; retrying`, retryAt, { ...after, retries: before.retries + 1 })
    }
}

function jobOf(invocation: CyclotronJobInvocationHogFunction): { id: string; lockId: string } | null {
    return invocation.queueSource === 'postgres-v2' && invocation.queueLockId
        ? { id: invocation.id, lockId: invocation.queueLockId }
        : null
}

function logResult(
    level: 'info' | 'warn' | 'error',
    mode: Exclude<DeliveryFenceMode, 'off'>,
    invocation: CyclotronJobInvocationHogFunction,
    deliveryKey: string,
    result: string,
    error?: unknown
): void {
    logger[level]('An email delivery record did not answer attempted', {
        mode,
        result,
        teamId: invocation.teamId,
        workflowId: invocation.functionId,
        actionId: invocation.state?.actionId,
        deliveryKey,
        ...(error === undefined ? {} : { error: String(error) }),
    })
}
