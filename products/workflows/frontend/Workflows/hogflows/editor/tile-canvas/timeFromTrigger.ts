import { getEdgeId } from '../../edgeId'
import type { HogFlowAction, HogFlowEdge } from '../../types'
import { isWindowDay } from './stepPresentation'
import { ActionOf } from './stepValues'
import { shortLabel } from './tileCanvasLayout'
import { executionOrder, FlowGraph, outgoingEdges } from './tileCanvasModel'

export interface TimeFromTrigger {
    minSeconds: number
    maxSeconds: number | null
}

export interface TimesFromTrigger {
    steps: Map<string, TimeFromTrigger>
    edges: Map<string, TimeFromTrigger>
}

type DurationUnit = 'd' | 'h' | 'm' | 's'

const SECONDS_PER_UNIT: Record<DurationUnit, number> = { d: 86400, h: 3600, m: 60, s: 1 }
const DURATION_PATTERN = /^([0-9]+(?:\.[0-9]+)?|\.[0-9]+)([dhms])$/

const DELAY_CEILINGS: Record<DurationUnit, number> = { d: 365, h: 24, m: 60, s: 60 }
const WAIT_CEILINGS: Record<DurationUnit, number> = { d: 30, h: 24, m: 60, s: 60 }
const DEFAULT_DATE_WAIT_CEILING = '30d'

const DAY_SECONDS = SECONDS_PER_UNIT.d
const WEEKDAYS = [0, 1, 2, 3, 4, 5, 6]
const CLOCK_CHANGE_SECONDS = SECONDS_PER_UNIT.h

const NO_WAIT: TimeFromTrigger = { minSeconds: 0, maxSeconds: 0 }
const UNKNOWN_WAIT: TimeFromTrigger = { minSeconds: 0, maxSeconds: null }

function durationSeconds(value: string | undefined | null, ceilings: Record<DurationUnit, number>): number | null {
    const parts = DURATION_PATTERN.exec(value ?? '')
    if (!parts) {
        return null
    }
    const unit = parts[2] as DurationUnit
    return Math.min(parseFloat(parts[1]), ceilings[unit]) * SECONDS_PER_UNIT[unit]
}

function exactly(seconds: number | null): TimeFromTrigger {
    return seconds === null ? UNKNOWN_WAIT : { minSeconds: seconds, maxSeconds: seconds }
}

function upTo(seconds: number | null): TimeFromTrigger {
    return { minSeconds: 0, maxSeconds: seconds }
}

function delayWait(action: ActionOf<'delay'>): TimeFromTrigger {
    if (action.config.delay_until) {
        return upTo(
            durationSeconds(action.config.max_delay_duration, DELAY_CEILINGS) ??
                durationSeconds(DEFAULT_DATE_WAIT_CEILING, DELAY_CEILINGS)
        )
    }
    return exactly(durationSeconds(action.config.delay_duration, DELAY_CEILINGS))
}

const CLOCK_PATTERN = /^([01]?[0-9]|2[0-3]):([0-5][0-9])$/

function clockSeconds(time: unknown): number | null {
    const parts = typeof time === 'string' ? CLOCK_PATTERN.exec(time) : null
    return parts ? Number(parts[1]) * 3600 + Number(parts[2]) * 60 : null
}

function openSecondsPerDay(time: ActionOf<'wait_until_time_window'>['config']['time']): number | null {
    if (time === 'any') {
        return DAY_SECONDS
    }
    if (!Array.isArray(time) || time.length !== 2) {
        return null
    }
    const [start, end] = time.map(clockSeconds)
    if (start === null || end === null) {
        return null
    }
    return end > start ? end - start : DAY_SECONDS - (start - end)
}

function timeWindowWait({ config }: ActionOf<'wait_until_time_window'>): TimeFromTrigger {
    const days = WEEKDAYS.filter((weekday) => isWindowDay(config.day, weekday))
    const openSeconds = openSecondsPerDay(config.time)
    if (!days.length || openSeconds === null) {
        return UNKNOWN_WAIT
    }
    const longestGapDays = Math.max(...days.map((day, index) => (days[(index + 1) % days.length] - day + 7) % 7 || 7))
    const closedSeconds = longestGapDays * DAY_SECONDS - openSeconds
    return closedSeconds > 0 ? upTo(closedSeconds + CLOCK_CHANGE_SECONDS) : NO_WAIT
}

function conditionWait(action: ActionOf<'wait_until_condition'>, edge: HogFlowEdge): TimeFromTrigger {
    if (!action.config.max_wait_duration) {
        return NO_WAIT
    }
    const timeout = durationSeconds(action.config.max_wait_duration, WAIT_CEILINGS)
    return edge.type === 'branch' ? upTo(timeout) : exactly(timeout)
}

function stepWait(action: HogFlowAction | undefined, edge: HogFlowEdge): TimeFromTrigger {
    switch (action?.type) {
        case 'delay':
            return delayWait(action)
        case 'wait_until_time_window':
            return timeWindowWait(action)
        case 'wait_until_condition':
            return conditionWait(action, edge)
        default:
            return NO_WAIT
    }
}

function hasFilters(action: HogFlowAction | undefined): boolean {
    const filters = action?.filters
    return [filters?.properties, filters?.events, filters?.actions].some((list) => (list?.length ?? 0) > 0)
}

function waitAlong(action: HogFlowAction | undefined, edge: HogFlowEdge): TimeFromTrigger {
    const wait = stepWait(action, edge)
    return edge.type === 'continue' && hasFilters(action) ? upTo(wait.maxSeconds) : wait
}

function plus(a: TimeFromTrigger, b: TimeFromTrigger): TimeFromTrigger {
    return {
        minSeconds: a.minSeconds + b.minSeconds,
        maxSeconds: a.maxSeconds === null || b.maxSeconds === null ? null : a.maxSeconds + b.maxSeconds,
    }
}

function spanning(a: TimeFromTrigger | undefined, b: TimeFromTrigger): TimeFromTrigger {
    if (!a) {
        return b
    }
    return {
        minSeconds: Math.min(a.minSeconds, b.minSeconds),
        maxSeconds: a.maxSeconds === null || b.maxSeconds === null ? null : Math.max(a.maxSeconds, b.maxSeconds),
    }
}

function loopStarts(workflow: FlowGraph, triggerIds: readonly string[]): string[] {
    const onPath = new Set<string>()
    const visited = new Set<string>()
    const starts: string[] = []
    triggerIds.forEach((triggerId) => {
        if (visited.has(triggerId)) {
            return
        }
        visited.add(triggerId)
        onPath.add(triggerId)
        const pending: [id: string, nextEdge: number][] = [[triggerId, 0]]
        while (pending.length) {
            const top = pending[pending.length - 1]
            const edge = outgoingEdges(workflow, top[0])[top[1]++]
            if (!edge) {
                onPath.delete(top[0])
                pending.pop()
            } else if (onPath.has(edge.to)) {
                starts.push(edge.to)
            } else if (!visited.has(edge.to)) {
                visited.add(edge.to)
                onPath.add(edge.to)
                pending.push([edge.to, 0])
            }
        }
    })
    return starts
}

export function timeFromTrigger(workflow: FlowGraph): TimesFromTrigger {
    const steps = new Map<string, TimeFromTrigger>()
    const edges = new Map<string, TimeFromTrigger>()
    const actionsById = new Map(workflow.actions.map((action) => [action.id, action]))
    const triggerIds = workflow.actions.filter((action) => action.type === 'trigger').map((action) => action.id)
    triggerIds.forEach((id) => steps.set(id, NO_WAIT))
    const order = executionOrder(workflow, triggerIds)
    const afterLoop = new Set(executionOrder(workflow, loopStarts(workflow, triggerIds)))
    let changed = true
    for (let pass = 0; changed && pass <= order.length; pass++) {
        changed = false
        order.forEach((id) => {
            const counted = steps.get(id)
            if (!counted) {
                return
            }
            const reached = afterLoop.has(id) ? { ...counted, maxSeconds: null } : counted
            steps.set(id, reached)
            outgoingEdges(workflow, id).forEach((edge) => {
                const taken = plus(reached, waitAlong(actionsById.get(id), edge))
                edges.set(getEdgeId(edge), taken)
                const before = steps.get(edge.to)
                const after = spanning(before, taken)
                changed ||= !before || before.minSeconds !== after.minSeconds || before.maxSeconds !== after.maxSeconds
                steps.set(edge.to, after)
            })
        })
    }
    return { steps, edges }
}

const UNIT_NAMES: [seconds: number, one: string, many: string][] = [
    [SECONDS_PER_UNIT.d, 'day', 'days'],
    [SECONDS_PER_UNIT.h, 'hour', 'hours'],
    [SECONDS_PER_UNIT.m, 'minute', 'minutes'],
    [SECONDS_PER_UNIT.s, 'second', 'seconds'],
]

function durationText(totalSeconds: number): string {
    let rest = Math.max(1, Math.ceil(Math.round(totalSeconds * 1000) / 1000))
    const parts: string[] = []
    for (const [seconds, one, many] of UNIT_NAMES) {
        const count = Math.floor(rest / seconds)
        rest -= count * seconds
        if (count > 0 && parts.length < 2) {
            parts.push(`${count} ${count === 1 ? one : many}`)
        }
    }
    return parts.join(' ')
}

export function reachedAfterTriggerText(time: TimeFromTrigger | undefined): string | undefined {
    if (!time) {
        return undefined
    }
    const { minSeconds, maxSeconds } = time
    if (maxSeconds === null) {
        return minSeconds > 0 ? `Reached ${durationText(minSeconds)} or more after the trigger` : undefined
    }
    if (maxSeconds === 0) {
        return undefined
    }
    const maxText = durationText(maxSeconds)
    if (minSeconds === 0) {
        return `Reached up to ${maxText} after the trigger`
    }
    const minText = durationText(minSeconds)
    return minText === maxText
        ? `Reached ${maxText} after the trigger`
        : `Reached ${minText} to ${maxText} after the trigger`
}

export function labelTooltip(label: string | undefined, reachedAfter: string | undefined): string | undefined {
    const fullLabel = label && label !== shortLabel(label) ? label.replace(/\.$/, '') : undefined
    return [fullLabel, reachedAfter].filter(Boolean).join('. ') || undefined
}
