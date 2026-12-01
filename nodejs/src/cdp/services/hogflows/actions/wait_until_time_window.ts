import { DateTime } from 'luxon'

import { HogFlowAction } from '~/cdp/schema/hogflow'
import { CyclotronJobInvocationHogFlow, CyclotronPerson } from '~/cdp/types'

import { findContinueAction } from '../hogflow-utils'
import { ActionHandler, ActionHandlerOptions, ActionHandlerResult } from './action.interface'
import { resolveTimezone } from './timezone'

type Action = Extract<HogFlowAction, { type: 'wait_until_time_window' }>

const DAY_NAMES = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday'] as const
const DAYS_IN_WEEK = DAY_NAMES.length

export class WaitUntilTimeWindowHandler implements ActionHandler {
    execute({
        invocation,
        action,
    }: ActionHandlerOptions<Extract<HogFlowAction, { type: 'wait_until_time_window' }>>): ActionHandlerResult {
        const nextTime = waitUntilTimeOrAbort(action, invocation)

        if (nextTime) {
            return { scheduledAt: nextTime }
        }

        return { nextAction: findContinueAction(invocation) }
    }
}

function isValidDay(date: DateTime, dateConfig: Action['config']['day']): boolean {
    if (dateConfig === 'any') {
        return true
    }

    const day = date.weekday
    const currentDay = DAY_NAMES[day - 1]

    if (dateConfig === 'weekday') {
        return day >= 1 && day <= 5
    }
    if (dateConfig === 'weekend') {
        return day === 6 || day === 7
    }
    if (Array.isArray(dateConfig)) {
        return dateConfig.includes(currentDay)
    }
    return false
}

class NoValidDayError extends Error {
    constructor() {
        super(`No day in the next ${DAYS_IN_WEEK} days matches the time window. Check its days and timezone.`)
    }
}

function waitUntilTimeOrAbort(action: Action, invocation: CyclotronJobInvocationHogFlow): DateTime | null {
    try {
        return getWaitUntilTime(action, invocation.person)
    } catch (error) {
        if (error instanceof NoValidDayError && invocation.state.currentAction) {
            invocation.state.currentAction.delayUntilUnresolved = true
        }
        throw error
    }
}

function getNextValidDay(now: DateTime, dateConfig: Action['config']['day']): DateTime {
    for (let daysAhead = 1; daysAhead <= DAYS_IN_WEEK; daysAhead++) {
        const day = now.startOf('day').plus({ days: daysAhead }).startOf('day')
        if (isValidDay(day, dateConfig)) {
            return day
        }
    }

    throw new NoValidDayError()
}

export const getWaitUntilTime = (
    action: Extract<HogFlowAction, { type: 'wait_until_time_window' }>,
    person?: CyclotronPerson
): DateTime | null => {
    const timezone = resolveTimezone(action.config, person)
    const now = DateTime.utc().setZone(timezone)
    const config = action.config

    if (config.time === 'any') {
        return isValidDay(now, config.day) ? null : getNextValidDay(now, config.day)
    }

    const [startTime, endTime] = config.time
    const [startHours, startMinutes] = startTime.split(':').map(Number)
    const [endHours, endMinutes] = endTime.split(':').map(Number)

    const startToday = now.set({ hour: startHours, minute: startMinutes, second: 0, millisecond: 0 })
    const endToday = now.set({ hour: endHours, minute: endMinutes, second: 0, millisecond: 0 })

    const wrapsMidnight = endToday <= startToday

    const isOpen = wrapsMidnight
        ? (now >= startToday && isValidDay(now, config.day)) ||
          (now <= endToday && isValidDay(now.minus({ days: 1 }), config.day))
        : now >= startToday && now <= endToday && isValidDay(now, config.day)

    if (isOpen) {
        return null
    }

    let nextStart = startToday
    if (nextStart <= now || !isValidDay(nextStart, config.day)) {
        nextStart = getNextValidDay(now, config.day).set({
            hour: startHours,
            minute: startMinutes,
            second: 0,
            millisecond: 0,
        })
    }

    return nextStart
}
