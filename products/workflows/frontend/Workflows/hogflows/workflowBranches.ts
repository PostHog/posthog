import type { HogFlowAction, HogFlowEdge } from './types'

const BRANCHING_ACTION_TYPES = ['conditional_branch', 'random_cohort_branch', 'wait_until_condition'] as const

const COMPLETE_DURATION_PATTERN = /^([0-9]+(?:\.[0-9]+)?|\.[0-9]+)([dhms])$/

const MAX_WAIT_AMOUNT_FOR_UNIT: Record<string, number> = {
    d: 30,
    h: 24,
    m: 60,
    s: 60,
}

export function isBranchingAction(action: Pick<HogFlowAction, 'type'>): boolean {
    return BRANCHING_ACTION_TYPES.includes(action.type as (typeof BRANCHING_ACTION_TYPES)[number])
}

function getWaitTimeoutLabel(maxWaitDuration: string | undefined): string | null {
    const parts = COMPLETE_DURATION_PATTERN.exec(maxWaitDuration ?? '')
    if (!parts) {
        return null
    }
    const [, amount, unit] = parts
    return `${Math.min(parseFloat(amount), MAX_WAIT_AMOUNT_FOR_UNIT[unit])}${unit}`
}

export function getWorkflowBranchLabel(action: HogFlowAction | undefined, edge: HogFlowEdge): string {
    if (action?.type === 'wait_until_condition') {
        if (edge.type === 'continue') {
            const timeout = getWaitTimeoutLabel(action.config.max_wait_duration)
            return timeout ? `No match within ${timeout}` : 'No match'
        }
        const { condition, events } = action.config
        if (condition?.name) {
            return condition.name
        }
        const waitsForEvent = events?.some(
            (eventConfig) =>
                (eventConfig.filters?.events?.length ?? 0) > 0 || (eventConfig.filters?.actions?.length ?? 0) > 0
        )
        if (!waitsForEvent) {
            return 'Condition matched'
        }
        const filters = condition?.filters
        const hasConditionFilters =
            (filters?.properties?.length ?? 0) > 0 ||
            (filters?.events?.length ?? 0) > 0 ||
            (filters?.actions?.length ?? 0) > 0
        return hasConditionFilters ? 'Condition or event matched' : 'Event received'
    }
    if (edge.type === 'continue') {
        return action?.type === 'random_cohort_branch' ? 'Fallback if no cohort has traffic' : 'No match'
    }

    if (!action) {
        return `If condition #${(edge.index ?? 0) + 1} matches`
    }

    switch (action.type) {
        case 'random_cohort_branch':
            return action.config.cohorts?.[edge.index ?? 0]?.name || `If cohort #${(edge.index ?? 0) + 1} matches`
        case 'conditional_branch':
            return action.config.conditions?.[edge.index ?? 0]?.name || `If condition #${(edge.index ?? 0) + 1} matches`
        default:
            return `If condition #${(edge.index ?? 0) + 1} matches`
    }
}
