import { DateTime } from 'luxon'
import { Counter } from 'prom-client'

import { HogFlow } from '~/cdp/schema/hogflow'

import { ConversionWatcherRow, CyclotronJobInvocationHogFlow, PinnedConversionGoal } from '../../types'
import { durationSeconds } from './duration'
import { hasEventOrActionTarget } from './hogflow-utils'

export function pinConversionGoal(hogFlow: HogFlow): PinnedConversionGoal | null {
    const properties = hogFlow.conversion?.filters?.length ? hogFlow.conversion.bytecode : undefined
    const events = (hogFlow.conversion?.events ?? [])
        .filter(hasEventOrActionTarget)
        .map((eventConfig) => eventConfig.filters?.bytecode)
        .filter((bytecode): bytecode is any[] => Array.isArray(bytecode) && bytecode.length > 0)

    if (!properties?.length && !events.length) {
        return null
    }
    return {
        ...(properties?.length ? { properties } : {}),
        ...(events.length ? { events } : {}),
    }
}

export function runStartedAt(invocation: CyclotronJobInvocationHogFlow): DateTime {
    return invocation.queueCreatedAt ?? DateTime.utc()
}

export function buildConversionWatcher(invocation: CyclotronJobInvocationHogFlow): ConversionWatcherRow | null {
    if (invocation.state.currentAction) {
        return null
    }
    const goal = pinConversionGoal(invocation.hogFlow)
    if (!goal) {
        return null
    }
    const distinctId = invocation.state.event?.distinct_id || null
    const personId = invocation.person?.id ?? invocation.state.personId ?? null
    if (!distinctId && !personId) {
        return null
    }
    return {
        id: invocation.id,
        team_id: invocation.hogFlow.team_id,
        function_id: invocation.hogFlow.id,
        run_id: invocation.id,
        parent_run_id: invocation.parentRunId ?? null,
        distinct_id: distinctId,
        person_id: personId,
        flow_version: invocation.state.flowVersion ?? null,
        goal,
        created_at: runStartedAt(invocation).toJSDate(),
        expires_at: new Date(Date.now() + conversionWindowMinutes(invocation.hogFlow) * 60_000),
    }
}

export const DEFAULT_CONVERSION_WINDOW_MINUTES = 90 * 24 * 60

export const MAX_CONVERSION_WINDOW_MINUTES = 365 * 24 * 60

const counterConversionWindowClamped = new Counter({
    name: 'cdp_conversion_window_clamped',
    help: 'Runs enrolled with a conversion window shortened to the cap because the workflow configured a longer one. Each one measures its conversion rate over a shorter period than the workflow asked for.',
})

const counterConversionWindowInvalid = new Counter({
    name: 'cdp_conversion_window_invalid',
    help: 'Runs whose stored conversion window string could not be parsed, so the run fell back to the default or legacy window instead of the one the workflow configured.',
})

function conversionWindowMinutes(hogFlow: HogFlow): number {
    const window = hogFlow.conversion?.window
    if (window) {
        const seconds = durationSeconds(window)
        if (seconds !== null && seconds > 0) {
            return clampWindow(seconds / 60, MAX_CONVERSION_WINDOW_MINUTES)
        }
        counterConversionWindowInvalid.inc()
    }
    return DEFAULT_CONVERSION_WINDOW_MINUTES
}

function clampWindow(minutes: number, ceiling: number): number {
    if (minutes > ceiling) {
        counterConversionWindowClamped.inc()
        return ceiling
    }
    return minutes
}
