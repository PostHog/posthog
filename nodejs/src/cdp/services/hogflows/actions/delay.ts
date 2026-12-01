import { DateTime, DurationLike } from 'luxon'

import { HogFlowAction } from '~/cdp/schema/hogflow'
import { CyclotronJobInvocationHogFlow } from '~/cdp/types'
import { execHog } from '~/cdp/utils/hog-exec'

import { ParsedDuration, SECONDS_PER_DURATION_UNIT, parseDuration } from '../duration'
import { findContinueAction } from '../hogflow-utils'
import { ActionHandler, ActionHandlerOptions, ActionHandlerResult } from './action.interface'
import { resolveTimezone } from './timezone'

export class DelayHandler implements ActionHandler {
    async execute({
        invocation,
        action,
    }: ActionHandlerOptions<Extract<HogFlowAction, { type: 'delay' }>>): Promise<ActionHandlerResult> {
        const nextScheduledAt = action.config.delay_until
            ? await scheduledAtFromInstant(action, invocation)
            : calculatedScheduledAt(
                  action.config.delay_duration ?? '',
                  invocation.state.currentAction?.startedAtTimestamp,
                  undefined,
                  MAX_DELAY_VALUE_FOR_DURATION_UNIT
              )

        if (nextScheduledAt) {
            return { scheduledAt: nextScheduledAt }
        }

        return { nextAction: findContinueAction(invocation) }
    }
}

const DEFAULT_MAX_DELAY_UNTIL = '30d'

const MAX_UNIX_SECONDS = 253402300799

function offsetSeconds(value: string): number | null {
    const parsed = parseDuration(value)
    if (!parsed) {
        return null
    }
    return (parsed.negative ? -1 : 1) * parsed.amount * SECONDS_PER_DURATION_UNIT[parsed.unit]
}

function maxDelaySeconds(value: string): number | null {
    const parsed = parseDuration(value)
    if (!parsed || parsed.negative) {
        return null
    }
    return clampedAmount(parsed, MAX_DELAY_VALUE_FOR_DURATION_UNIT) * SECONDS_PER_DURATION_UNIT[parsed.unit]
}

function clampedAmount(parsed: ParsedDuration, ceilings: DurationCeilings): number {
    return Math.min(ceilings[parsed.unit], parsed.amount)
}

function instantFromHogValue(value: unknown, zone: string): DateTime | null {
    if (value && typeof value === 'object' && '__hogDateTime__' in (value as Record<string, unknown>)) {
        const seconds = (value as { dt?: unknown }).dt
        if (typeof seconds !== 'number' || !Number.isFinite(seconds)) {
            return null
        }
        const asHogDateTime = DateTime.fromSeconds(seconds, { zone: 'UTC' })
        return asHogDateTime.isValid ? asHogDateTime : null
    }
    if (typeof value === 'number') {
        if (value > MAX_UNIX_SECONDS) {
            return null
        }
        const asSeconds = DateTime.fromSeconds(value, { zone: 'UTC' })
        return asSeconds.isValid ? asSeconds : null
    }
    if (typeof value === 'string') {
        const parsed = DateTime.fromISO(value, { zone })
        return parsed.isValid ? parsed : null
    }
    return null
}

async function scheduledAtFromInstant(
    action: Extract<HogFlowAction, { type: 'delay' }>,
    invocation: CyclotronJobInvocationHogFlow
): Promise<DateTime | null> {
    const config = action.config.delay_until!
    const startedAtTimestamp = invocation.state.currentAction?.startedAtTimestamp
    if (!startedAtTimestamp) {
        throw new Error("'startedAtTimestamp' is not set or is invalid")
    }

    if (!Array.isArray(config.bytecode) || config.bytecode.length === 0) {
        throw new Error(`Could not read the date to wait for: ${config.bytecode_error ?? 'no compiled expression'}`)
    }

    const globals = { ...invocation.filterGlobals, variables: invocation.state.variables }
    const { execResult, error } = await execHog(config.bytecode, { globals })
    const evaluationError = error ?? execResult?.error
    const zone = resolveTimezone(config, invocation.person)

    const previous = invocation.state.currentAction?.delayUntilAt
    const instant =
        (evaluationError ? null : instantFromHogValue(execResult?.result, zone)) ??
        (previous ? DateTime.fromISO(previous, { zone: 'UTC' }) : null)
    if (!instant) {
        if (invocation.state.currentAction) {
            invocation.state.currentAction.delayUntilUnresolved = true
        }
        throw new Error(
            evaluationError
                ? `Could not read the date to wait for: ${String(evaluationError)}`
                : 'The date to wait for did not evaluate to a date'
        )
    }
    if (invocation.state.currentAction) {
        invocation.state.currentAction.delayUntilAt = instant.toISO() ?? undefined
        delete invocation.state.currentAction.delayUntilUnresolved
    }

    const offset = config.offset ? offsetSeconds(config.offset) : 0
    if (offset === null) {
        throw new Error(`Invalid offset: ${config.offset}`)
    }

    const target = instant.plus({ seconds: offset })
    const maxSeconds =
        maxDelaySeconds(action.config.max_delay_duration ?? DEFAULT_MAX_DELAY_UNTIL) ??
        maxDelaySeconds(DEFAULT_MAX_DELAY_UNTIL)!
    const cap = DateTime.fromMillis(startedAtTimestamp).toUTC().plus({ seconds: maxSeconds })
    if (!target.isValid) {
        return offset > 0 && DateTime.utc() < cap ? cap : null
    }
    const scheduledAt = target > cap ? cap : target

    return DateTime.utc() >= scheduledAt ? null : scheduledAt
}

const LUXON_UNIT = { d: 'days', h: 'hours', m: 'minutes', s: 'seconds' } as const

type DurationCeilings = Record<string, number>

export const MAX_DELAY_VALUE_FOR_DURATION_UNIT: DurationCeilings = {
    d: 365,
    h: 24,
    m: 60,
    s: 60,
}

export const MAX_WAIT_VALUE_FOR_DURATION_UNIT: DurationCeilings = {
    d: 30,
    h: 24,
    m: 60,
    s: 60,
}

export function calculatedScheduledAt(
    value: string,
    startedAtTimestamp?: number,
    maxDelaySeconds?: number,
    ceilings: DurationCeilings = MAX_WAIT_VALUE_FOR_DURATION_UNIT
): DateTime | null {
    const actionStartedAt = startedAtTimestamp ? DateTime.fromMillis(startedAtTimestamp).toUTC() : null

    if (!actionStartedAt || !actionStartedAt.isValid) {
        throw new Error("'startedAtTimestamp' is not set or is invalid")
    }

    const parsed = parseDuration(value)

    if (!parsed || parsed.negative) {
        throw new Error(`Invalid duration: ${value}`)
    }

    const duration: DurationLike = { [LUXON_UNIT[parsed.unit]]: clampedAmount(parsed, ceilings) }

    const waitUntilTime = actionStartedAt.plus(duration)

    if (DateTime.utc().diff(waitUntilTime).as('seconds') > 0) {
        return null
    }

    if (!maxDelaySeconds) {
        return waitUntilTime
    }

    let scheduledAt = DateTime.utc().plus({ seconds: maxDelaySeconds })

    if (waitUntilTime.diff(scheduledAt).as('seconds') < 0) {
        scheduledAt = waitUntilTime
    }

    return scheduledAt
}
