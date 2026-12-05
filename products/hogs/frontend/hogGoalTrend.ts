import type {
    HogGoalApi,
    HogGoalDirectionEnumApi,
    HogGoalTrendApi,
    HogTaskApi,
    HogTopicStateApi,
} from './generated/api.schemas'
import { visibleTask } from './hogWorkState'

export type GoalDirection = HogGoalDirectionEnumApi

export const GOAL_DIRECTIONS: GoalDirection[] = ['up', 'down']

export const DIRECTION_LABELS: Record<GoalDirection, string> = {
    up: 'Higher is better',
    down: 'Lower is better',
}

const TREND_LABELS: Record<HogGoalTrendApi['direction'], string> = {
    better: 'Better',
    worse: 'Worse',
    flat: 'Flat',
    unknown: 'No trend yet',
}

const count = new Intl.NumberFormat('en-US', { maximumFractionDigits: 2 })
const rate = new Intl.NumberFormat('en-US', { style: 'percent', maximumFractionDigits: 1 })
const change = new Intl.NumberFormat('en-US', { style: 'percent', maximumFractionDigits: 0 })

export function goalDirection(value: string | undefined): GoalDirection {
    return value === 'down' ? 'down' : 'up'
}

export function trendLabel(trend: HogGoalTrendApi): string {
    return TREND_LABELS[trend.direction]
}

export function trendHeadline(trend: HogGoalTrendApi): string {
    const before = `the ${trend.period_days} days before`
    switch (trend.direction) {
        case 'better':
            return `Better than ${before}`
        case 'worse':
            return `Worse than ${before}`
        case 'flat':
            return `About the same as ${before}`
        case 'unknown':
            return 'No trend yet'
    }
}

function measured(trend: HogGoalTrendApi): number[] {
    return [trend.current, trend.previous].filter((value): value is number => value !== null)
}

function isRate(trend: HogGoalTrendApi): boolean {
    const values = measured(trend)
    const withinUnit = values.every((value) => value >= 0 && value <= 1)
    const fractional = values.some((value) => !Number.isInteger(value))
    return values.length > 0 && withinUnit && fractional
}

export function trendValue(trend: HogGoalTrendApi, value: number | null): string {
    if (value === null) {
        return 'No data'
    }
    return isRate(trend) ? rate.format(value) : count.format(value)
}

export function trendMovement(trend: HogGoalTrendApi): 'up' | 'down' | 'none' {
    const { current, previous } = trend
    if (current === null || previous === null || current === previous) {
        return 'none'
    }
    return current > previous ? 'up' : 'down'
}

export function trendChange(trend: HogGoalTrendApi): string | null {
    if (trend.change_pct === null) {
        return null
    }
    const size = change.format(Math.abs(trend.change_pct))
    const movement = trendMovement(trend)
    if (movement === 'none' || size === '0%') {
        return 'No change'
    }
    return movement === 'up' ? `Up ${size}` : `Down ${size}`
}

export function periodLabels(trend: HogGoalTrendApi): { current: string; previous: string } {
    return { current: `Last ${trend.period_days} days`, previous: `${trend.period_days} days before` }
}

export function worseFirst(goals: HogGoalApi[]): HogGoalApi[] {
    const isWorse = (goal: HogGoalApi): boolean => goal.trend?.direction === 'worse'
    return [...goals.filter(isWorse), ...goals.filter((goal) => !isWorse(goal))]
}

export function goalInvestigation(context: HogTopicStateApi, goal: string): HogTaskApi | null {
    const tasks = context.tasks.filter((task) => task.goal_id === goal && visibleTask(task))
    return tasks.sort((a, b) => b.created_at.localeCompare(a.created_at))[0] ?? null
}

export function lastChecked(goals: HogGoalApi[]): string | null {
    const times = goals.map((goal) => goal.trend?.checked_at).filter((time): time is string => !!time)
    return times.sort().at(-1) ?? null
}
