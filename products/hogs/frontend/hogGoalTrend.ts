import type {
    CalendarUnitEnumApi,
    HogGoalApi,
    HogGoalDirectionEnumApi,
    HogGoalResearchModeEnumApi,
    HogGoalRoleEnumApi,
    HogGoalTrendApi,
    HogGoalWindowApi,
    HogPendingGoalResearchApi,
    HogTopicStateApi,
} from './generated/api.schemas'

export type GoalDirection = HogGoalDirectionEnumApi
export type GoalPeriod = CalendarUnitEnumApi
export type GoalRole = HogGoalRoleEnumApi
export type GoalState = HogGoalTrendApi['state']

export const DIRECTION_LABELS: Record<GoalDirection, string> = {
    up: 'Higher is better',
    down: 'Lower is better',
}

export const ROLE_LABELS: Record<GoalRole, string> = {
    primary: 'Primary goal',
    secondary: 'Secondary goal',
}

export const GOAL_PERIODS: GoalPeriod[] = ['day', 'week', 'month']

export const PERIOD_LABELS: Record<GoalPeriod, string> = {
    day: 'Each day',
    week: 'Each week',
    month: 'Each month',
}

const TREND_LABELS: Record<GoalState, string> = {
    better: 'Better',
    worse: 'Worse',
    flat: 'Flat',
    learning: 'Learning',
    unknown: 'Cannot compare',
}

const TREND_HEADLINES: Record<GoalState, string> = {
    better: 'Better than normal',
    worse: 'Worse than normal',
    flat: 'Within the normal range',
    learning: 'Learning the normal range',
    unknown: 'Cannot compare yet',
}

const RESEARCH_REASONS: Record<HogGoalResearchModeEnumApi, string> = {
    recover: 'Research is due to find why it got worse.',
    explain: 'Research is due to explain the change.',
    opportunity: 'Research is due to look for a way to move it.',
    measure: 'Research is due to measure the result.',
}

const counts = [0, 1, 2].map((digits) => new Intl.NumberFormat('en-US', { maximumFractionDigits: digits }))
const rate = new Intl.NumberFormat('en-US', { style: 'percent', maximumFractionDigits: 1 })
const day = new Intl.DateTimeFormat('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' })
const month = new Intl.DateTimeFormat('en-US', { month: 'long', year: 'numeric', timeZone: 'UTC' })

export function goalDirection(value: string | undefined): GoalDirection {
    return value === 'down' ? 'down' : 'up'
}

export function goalPeriod(value: string | undefined): GoalPeriod {
    return value === 'day' || value === 'month' ? value : 'week'
}

export function rhythmText(period: GoalPeriod): string {
    return `Checked ${PERIOD_LABELS[period].toLowerCase()}`
}

export function trendLabel(trend: HogGoalTrendApi): string {
    return TREND_LABELS[trend.state]
}

export function trendHeadline(trend: HogGoalTrendApi): string {
    return TREND_HEADLINES[trend.state]
}

export function researchReason(research: HogPendingGoalResearchApi): string {
    return RESEARCH_REASONS[research.mode]
}

function isRate(goal: HogGoalApi): boolean {
    const sample = goal.baseline?.representative
    if (sample) {
        return sample.entrants !== null
    }
    const value = goal.trend?.value ?? null
    return value !== null && value > 0 && value < 1 && !Number.isInteger(value)
}

export function goalValue(goal: HogGoalApi, value: number | null): string {
    if (value === null) {
        return 'No data'
    }
    if (isRate(goal)) {
        return rate.format(value)
    }
    const size = Math.abs(value)
    return counts[size >= 100 ? 0 : size >= 10 ? 1 : 2].format(value)
}

export function normalRange(goal: HogGoalApi): { level: string; range: string } | null {
    const { baseline } = goal
    if (!baseline) {
        return null
    }
    const low = goalValue(goal, Math.max(0, baseline.center - baseline.band))
    const high = goalValue(goal, baseline.center + baseline.band)
    return { level: goalValue(goal, baseline.center), range: `${low} to ${high}` }
}

function lastDay(window: HogGoalWindowApi): Date {
    const end = new Date(`${window.end}T00:00:00Z`)
    end.setUTCDate(end.getUTCDate() - 1)
    return end
}

export function windowLabel(window: HogGoalWindowApi, period: GoalPeriod): string {
    const start = new Date(`${window.start}T00:00:00Z`)
    const end = lastDay(window)
    if (period === 'month') {
        return month.format(start)
    }
    if (period === 'day' || start.getTime() === end.getTime()) {
        return day.format(start)
    }
    return `${day.format(start)} to ${day.format(end)}`
}

export function latestLabel(period: GoalPeriod): string {
    return `Latest ${period}`
}

export function flatText(goal: HogGoalApi): string | null {
    const periods = goal.flat_periods
    if (goal.trend?.state !== 'flat' || periods < 2) {
        return null
    }
    return `Within the normal range for ${periods} ${goal.rhythm.period}s in a row.`
}

export function canAcceptBaseline(goal: HogGoalApi): boolean {
    const changed = goal.trend?.state === 'better' || goal.trend?.state === 'worse'
    return changed && goal.baseline !== null && !goal.baseline_requested
}

export function suggestedRhythm(goal: HogGoalApi): GoalPeriod | null {
    const suggestion = goal.suggested_rhythm
    return suggestion && suggestion !== goal.rhythm.period ? suggestion : null
}

export function goalResearch(context: HogTopicStateApi, goal: HogGoalApi): HogPendingGoalResearchApi | null {
    return (
        context.pending_goal_research.find(
            (research) =>
                research.goal_id === goal.id &&
                research.goal_revision === goal.revision &&
                research.status === 'pending'
        ) ?? null
    )
}

export function goalRoles(goals: HogGoalApi[]): { primary: HogGoalApi | null; secondary: HogGoalApi[] } {
    return {
        primary: goals.find((goal) => goal.role === 'primary') ?? null,
        secondary: goals.filter((goal) => goal.role === 'secondary'),
    }
}

export function overviewGoals(goals: HogGoalApi[]): HogGoalApi[] {
    const { primary, secondary } = goalRoles(goals)
    const isWorse = (goal: HogGoalApi): boolean => goal.trend?.state === 'worse'
    return [...(primary ? [primary] : []), ...secondary.filter(isWorse), ...secondary.filter((goal) => !isWorse(goal))]
}

export function hasDigits(text: string): boolean {
    return /\d/.test(text)
}
