import { RRule } from 'rrule'

import { dayjs } from 'lib/dayjs'

import { AnyPropertyFilter } from '~/types'

import type {
    HogFlowScheduleApi,
    SendCalendarBatchJobApi,
    SendCalendarFlowApi,
    UserBasicApi,
} from 'products/workflows/frontend/generated/api.schemas'

import { audienceCohortIds, isCohortInclusion, withCohortExclusionOperator } from '../Broadcasts/audience/audienceList'
import { manageDisabledReason } from '../Broadcasts/broadcastLifecycle'
import {
    fakeUtcToReal,
    ONE_TIME_RRULE,
    isOneTimeSchedule,
    parseRRuleToState,
    scheduleToText,
    stateToRRule,
} from '../Workflows/hogflows/steps/components/rrule-helpers'

export type CalendarView = 'month' | 'week'
export type CalendarTypeFilter = 'all' | 'broadcasts' | 'workflows'
export type CalendarSendKind = 'broadcast' | 'workflow'
export type CalendarSendState = 'planned' | 'paused' | 'sending' | 'sent' | 'failed'

export interface CalendarSend {
    key: string
    flowId: string
    name: string
    kind: CalendarSendKind
    state: CalendarSendState
    at: dayjs.Dayjs
    repeat: string | null
    isRecurring: boolean
    createdBy: UserBasicApi | null
    schedule: HogFlowScheduleApi | null
    userAccessLevel: string | null
    audience: SendAudience
    categoryId: string | null
}

export interface SendAudience {
    cohortIds: number[]
    filters: AnyPropertyFilter[]
    accounts: boolean
    address: string | null
}

export interface CalendarRange {
    start: dayjs.Dayjs
    end: dayjs.Dayjs
}

const MAX_SENDS_PER_SCHEDULE = 200

export function sendAudience(
    flow: Pick<SendCalendarFlowApi, 'trigger_type' | 'audience_properties' | 'audience_type' | 'email_to'>
): SendAudience {
    if (flow.trigger_type !== 'batch') {
        return { cohortIds: [], filters: [], accounts: false, address: flow.email_to || null }
    }
    return audienceFromProperties(
        flow.audience_properties as unknown as AnyPropertyFilter[],
        flow.audience_type === 'accounts'
    )
}

export function audienceFromProperties(properties: AnyPropertyFilter[], accounts = false): SendAudience {
    return {
        cohortIds: audienceCohortIds(properties.filter(isCohortInclusion)),
        filters: properties.filter((filter) => !isCohortInclusion(filter)).map(withCohortExclusionOperator),
        accounts,
        address: null,
    }
}

export function matchesTypeFilter(
    flow: Pick<SendCalendarFlowApi, 'origin_product'>,
    filter: CalendarTypeFilter
): boolean {
    if (filter === 'all') {
        return true
    }
    return (flow.origin_product === 'broadcasts') === (filter === 'broadcasts')
}

function normalizedRule(rrule: string): string | null {
    try {
        const { dtstart: _dtstart, ...options } = RRule.parseString(rrule)
        const text = new RRule({ ...options, interval: options.interval ?? 1 }).toString().replace('RRULE:', '')
        return text.split(';').sort().join(';')
    } catch {
        return null
    }
}

function fitsScheduleEditor(schedule: Pick<HogFlowScheduleApi, 'rrule' | 'starts_at'>): boolean {
    const original = normalizedRule(schedule.rrule)
    return (
        original !== null &&
        normalizedRule(stateToRRule(parseRRuleToState(schedule.rrule), schedule.starts_at)) === original
    )
}

export function describeRepeat(schedule: Pick<HogFlowScheduleApi, 'rrule' | 'starts_at'>): string {
    if (isOneTimeSchedule(schedule.rrule)) {
        return 'Once'
    }
    const text = fitsScheduleEditor(schedule)
        ? scheduleToText(parseRRuleToState(schedule.rrule), schedule.starts_at)
        : normalizedRule(schedule.rrule) !== null
          ? new RRule(RRule.parseString(schedule.rrule)).toText()
          : ''
    return text ? text.charAt(0).toUpperCase() + text.slice(1) : 'Repeats'
}

export function scheduleSendTimes(
    schedule: Pick<HogFlowScheduleApi, 'rrule' | 'starts_at' | 'timezone'>,
    range: CalendarRange,
    maxSends: number = MAX_SENDS_PER_SCHEDULE
): dayjs.Dayjs[] {
    const timezone = schedule.timezone || 'UTC'
    const toFakeUtc = (time: dayjs.Dayjs): Date => {
        const local = time.tz(timezone)
        return new Date(
            Date.UTC(local.year(), local.month(), local.date(), local.hour(), local.minute(), local.second())
        )
    }
    try {
        const rule = new RRule({ ...RRule.parseString(schedule.rrule), dtstart: toFakeUtc(dayjs(schedule.starts_at)) })
        return rule
            .between(toFakeUtc(range.start), toFakeUtc(range.end), true, (_, index) => index < maxSends)
            .map((date) => fakeUtcToReal(date, timezone))
            .filter((time) => !time.isBefore(range.start) && time.isBefore(range.end))
    } catch {
        return []
    }
}

export function calendarSendsForFlow(
    flow: SendCalendarFlowApi,
    range: CalendarRange,
    now: dayjs.Dayjs,
    maxSendsPerSchedule: number = MAX_SENDS_PER_SCHEDULE
): CalendarSend[] {
    const base = {
        flowId: flow.id,
        name: flow.name || 'Untitled',
        kind: (flow.origin_product === 'broadcasts' ? 'broadcast' : 'workflow') as CalendarSendKind,
        createdBy: flow.created_by ?? null,
        userAccessLevel: flow.user_access_level ?? null,
        audience: sendAudience(flow),
        categoryId: flow.message_category_id,
    }
    const sends: CalendarSend[] = []
    const future: CalendarRange = { start: now.isAfter(range.start) ? now : range.start, end: range.end }
    if (future.start.isBefore(future.end)) {
        for (const schedule of flow.schedules) {
            if (schedule.status === 'completed') {
                continue
            }
            const repeat = describeRepeat(schedule)
            const isRecurring = !isOneTimeSchedule(schedule.rrule)
            for (const at of scheduleSendTimes(schedule, future, maxSendsPerSchedule)) {
                sends.push({
                    ...base,
                    key: `${schedule.id}:${at.valueOf()}`,
                    state: schedule.status === 'paused' ? 'paused' : 'planned',
                    at,
                    repeat,
                    isRecurring,
                    schedule,
                })
            }
        }
    }
    for (const job of flow.batch_jobs) {
        const at = dayjs(job.created_at)
        if (at.isBefore(range.start) || !at.isBefore(range.end)) {
            continue
        }
        sends.push({
            ...base,
            key: job.id,
            state: batchJobState(job.status),
            at,
            repeat: null,
            isRecurring: false,
            schedule: null,
        })
    }
    return sends
}

function batchJobState(status: SendCalendarBatchJobApi['status']): CalendarSendState {
    if (status === 'completed' || status === 'partially_failed') {
        return 'sent'
    }
    if (status === 'failed' || status === 'cancelled') {
        return 'failed'
    }
    return 'sending'
}

export function moveBlockedReason(
    send: Pick<CalendarSend, 'state' | 'schedule' | 'userAccessLevel' | 'at'>,
    now: dayjs.Dayjs = dayjs()
): string | null {
    if (send.state === 'sent' || send.state === 'failed' || !send.at.isAfter(now)) {
        return 'This send already went out.'
    }
    if (send.state === 'sending') {
        return 'This send is in progress.'
    }
    if (send.state === 'paused' || !send.schedule) {
        return 'This schedule is paused. Open it to schedule it again.'
    }
    const accessReason = manageDisabledReason(send.userAccessLevel)
    if (accessReason) {
        return accessReason
    }
    if (!isOneTimeSchedule(send.schedule.rrule)) {
        if (!fitsScheduleEditor(send.schedule)) {
            return 'Open the schedule to move a send that repeats this way.'
        }
        const state = parseRRuleToState(send.schedule.rrule)
        if (state.frequency !== 'weekly' || (state.interval !== 1 && state.weekdays.length !== 1)) {
            return 'Open the schedule to move a send that repeats this way.'
        }
    }
    return null
}

function shiftDays(time: dayjs.Dayjs, days: number, timezone: string): dayjs.Dayjs {
    const local = time.tz(timezone)
    const date = dayjs.utc(local.format('YYYY-MM-DD')).add(days, 'day').format('YYYY-MM-DD')
    return dayjs.tz(`${date} ${local.format('HH:mm:ss')}`, timezone)
}

export function dropTarget(
    send: Pick<CalendarSend, 'at' | 'schedule'>,
    day: string,
    timezone: string,
    now: dayjs.Dayjs
): { days: number; at: dayjs.Dayjs } | null {
    const days = dayjs.utc(day).diff(dayjs.utc(send.at.tz(timezone).format('YYYY-MM-DD')), 'day')
    if (days === 0 || !send.schedule) {
        return null
    }
    const at = shiftDays(send.at, days, send.schedule.timezone || 'UTC')
    return at.isAfter(now) ? { days, at } : null
}

export function movedScheduleFields(
    schedule: Pick<HogFlowScheduleApi, 'rrule' | 'starts_at' | 'timezone'>,
    days: number,
    now: dayjs.Dayjs = dayjs()
): { starts_at: string; rrule: string } {
    const timezone = schedule.timezone || 'UTC'
    const startsAt = dayjs(schedule.starts_at)
    if (isOneTimeSchedule(schedule.rrule)) {
        const sendsAt = scheduleSendTimes(schedule, { start: startsAt, end: startsAt.add(1, 'year') })[0] ?? startsAt
        return { starts_at: shiftDays(sendsAt, days, timezone).toISOString(), rrule: ONE_TIME_RRULE }
    }
    const nextSend =
        scheduleSendTimes(schedule, { start: now, end: now.add(1, 'year') })[0] ?? dayjs(schedule.starts_at)
    const starts_at = shiftDays(nextSend, days, timezone).toISOString()
    const state = parseRRuleToState(schedule.rrule)
    const weekdays = state.weekdays.map((weekday) => (((weekday + days) % 7) + 7) % 7)
    const endCount =
        state.endType === 'after_count'
            ? Math.max(1, state.endCount - scheduleSendTimes(schedule, { start: startsAt, end: now }).length)
            : state.endCount
    const endDate = state.endDate ? dayjs.utc(state.endDate).add(days, 'day').format('YYYY-MM-DD') : null
    return { starts_at, rrule: stateToRRule({ ...state, weekdays, endCount, endDate }, starts_at) }
}

export function calendarDays(view: CalendarView, anchor: string, weekStartDay: number): string[] {
    const anchorDay = dayjs.utc(anchor)
    const first = view === 'month' ? anchorDay.startOf('month') : anchorDay
    const offset = (first.day() - weekStartDay + 7) % 7
    const gridStart = first.subtract(offset, 'day')
    const length = view === 'week' ? 7 : Math.ceil((offset + first.daysInMonth()) / 7) * 7
    return Array.from({ length }, (_, index) => gridStart.add(index, 'day').format('YYYY-MM-DD'))
}

export function calendarRange(days: string[], timezone: string): CalendarRange {
    const dayAfterLast = dayjs
        .utc(days[days.length - 1])
        .add(1, 'day')
        .format('YYYY-MM-DD')
    return { start: dayjs.tz(days[0], timezone), end: dayjs.tz(dayAfterLast, timezone) }
}

export function shiftAnchor(view: CalendarView, anchor: string, direction: 1 | -1): string {
    return dayjs.utc(anchor).add(direction, view).format('YYYY-MM-DD')
}

export function periodLabel(view: CalendarView, anchor: string, days: string[]): string {
    if (view === 'month') {
        return dayjs.utc(anchor).format('MMMM YYYY')
    }
    const first = dayjs.utc(days[0])
    const last = dayjs.utc(days[days.length - 1])
    if (first.year() !== last.year()) {
        return `${first.format('MMM D, YYYY')} to ${last.format('MMM D, YYYY')}`
    }
    if (first.month() !== last.month()) {
        return `${first.format('MMM D')} to ${last.format('MMM D, YYYY')}`
    }
    return `${first.format('MMM D')} to ${last.format('D, YYYY')}`
}

export function groupSendsByDay(sends: CalendarSend[], timezone: string): Record<string, CalendarSend[]> {
    const byDay: Record<string, CalendarSend[]> = {}
    for (const send of [...sends].sort((a, b) => a.at.valueOf() - b.at.valueOf())) {
        const day = send.at.tz(timezone).format('YYYY-MM-DD')
        ;(byDay[day] ??= []).push(send)
    }
    return byDay
}

export function splitRange(range: CalendarRange, maxDays: number): CalendarRange[] {
    const pieces: CalendarRange[] = []
    const maxPieceMs = maxDays * 24 * 60 * 60 * 1000
    const endMs = range.end.valueOf()
    let start = range.start
    while (start.valueOf() < endMs) {
        const pieceEndMs = start.valueOf() + maxPieceMs
        const end = pieceEndMs < endMs ? dayjs(pieceEndMs) : range.end
        pieces.push({ start, end })
        start = end
    }
    return pieces
}

export function mergeCalendarFlows(loads: SendCalendarFlowApi[][]): SendCalendarFlowApi[] {
    const byId = new Map<string, SendCalendarFlowApi>()
    for (const flow of loads.flat()) {
        const known = byId.get(flow.id)
        if (!known) {
            byId.set(flow.id, flow)
            continue
        }
        const runIds = new Set(known.batch_jobs.map((run) => run.id))
        byId.set(flow.id, {
            ...known,
            batch_jobs: [...known.batch_jobs, ...flow.batch_jobs.filter((run) => !runIds.has(run.id))],
        })
    }
    return [...byId.values()]
}
