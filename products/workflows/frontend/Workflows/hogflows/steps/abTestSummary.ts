import type { ExperimentApi } from 'products/experiments/frontend/generated/api.schemas'

import type { HogFlow } from '../types'
import { experimentSplit } from './abTestSplitsLogic'

export type ABTestState = 'testing' | 'winner' | 'stopped'

type VariantStats = { key: string; number_of_samples: number; sum: number }
type DeltaResult = { significant?: boolean; credible_interval?: number[] | null; confidence_interval?: number[] | null }

// The auto-ship job counts a guardrail with too few events for Experiments' inference once its higher branch has this many.
const SPARSE_EVENTS = 5
// The auto-ship job's floors: a week with 100 people judged per branch, or a day with 1,000. Each also waits out the judging window.
const FLOORS = [
    { days: 7, people: 100 },
    { days: 1, people: 1000 },
]
const UNIT_DAYS: Record<string, number> = {
    second: 1 / 86400,
    minute: 1 / 1440,
    hour: 1 / 24,
    day: 1,
    week: 7,
    month: 30,
}

/** The variant the flag serves to everyone, which a ship or a stop sets, or null while it still splits. */
export function shippedVariant(experiment: Pick<ExperimentApi, 'feature_flag'>): string | null {
    return Object.entries(experimentSplit(experiment)).find(([, rollout]) => rollout === 100)?.[0] ?? null
}

export function abTestState(
    experiment: Pick<ExperimentApi, 'start_date' | 'status' | 'conclusion' | 'feature_flag'>
): ABTestState | null {
    if (!experiment.start_date) {
        return null
    }
    // The auto-ship job only judges a running experiment, so a paused one won't ship either.
    if (experiment.status === 'running') {
        return 'testing'
    }
    // The auto-ship concludes won or lost and rolls the winner out, while ending a test in Experiments leaves the flag split.
    const won = experiment.conclusion === 'won' || experiment.conclusion === 'lost'
    return won && shippedVariant(experiment) ? 'winner' : 'stopped'
}

export function variantLabel(key: string, holdout = false): string {
    return key === 'control' ? 'Control' : holdout ? 'Holdout' : 'Challenger'
}

export function windowDays(metric: {
    conversion_window?: number | null
    conversion_window_unit?: string | null
}): number {
    return (metric.conversion_window ?? 0) * (UNIT_DAYS[metric.conversion_window_unit ?? 'day'] ?? 0)
}

/** How far the test is toward the floor it can ship at, by days in and people judged per branch. */
export function abTestMaturity(
    ageDays: number,
    judgingDays: number,
    judged: number
): { days: number; targetDays: number; judged: number; targetPeople: number; percent: number; ready: boolean } {
    const floor = judged >= FLOORS[1].people ? FLOORS[1] : FLOORS[0]
    // The job compares the exact age, so only the target it shows is rounded.
    const minDays = Math.max(floor.days, judgingDays)
    return {
        days: Math.floor(ageDays),
        targetDays: Math.ceil(minDays),
        judged,
        targetPeople: floor.people,
        percent: 100 * Math.min(1, ageDays / minDays, judged / floor.people),
        ready: ageDays >= minDays && judged >= floor.people,
    }
}

/** The line under the progress bar, which says what the bar is still waiting for. */
export function maturityCaption(maturity: ReturnType<typeof abTestMaturity>): string {
    const people = maturity.judged.toLocaleString()
    if (maturity.ready) {
        return `${maturity.days} days in, ${people} people judged per branch. Enough to call.`
    }
    const days =
        maturity.days < maturity.targetDays
            ? `Day ${maturity.days} of ${maturity.targetDays}`
            : `${maturity.days} days in`
    return `${days}, ${people} of ${maturity.targetPeople.toLocaleString()} people judged per branch`
}

export function rate(stats: VariantStats | null | undefined): number | null {
    return stats?.number_of_samples ? stats.sum / stats.number_of_samples : null
}

/** The variant with the higher conversion rate, and how much higher it is than the other one. */
export function leadingVariant(
    control: VariantStats | null | undefined,
    challenger: VariantStats | null | undefined
): { key: string; lift: number | null } | null {
    const [controlRate, challengerRate] = [rate(control), rate(challenger)]
    if (controlRate === null || challengerRate === null || controlRate === challengerRate) {
        return null
    }
    const [leader, other] = challengerRate > controlRate ? ['test', controlRate] : ['control', challengerRate]
    // Against no conversions at all, the lead has no ratio to show.
    return { key: leader, lift: other ? Math.max(controlRate, challengerRate) / other - 1 : null }
}

export function deltaInterval(result: DeltaResult | null | undefined): number[] | null {
    return result?.credible_interval ?? result?.confidence_interval ?? null
}

/** The variant a guardrail counts more harm for, by the auto-ship job's rules, or null when it can't tell them apart. */
export function guardrailWorseFor(
    control: VariantStats | null | undefined,
    challenger: (VariantStats & DeltaResult) | null | undefined,
    goal: string | null | undefined
): string | null {
    const interval = deltaInterval(challenger)
    const [controlRate, challengerRate] = [rate(control), rate(challenger)]
    let higher: string | null = null
    if (interval) {
        // A Bayesian result is significant before its interval clears zero, so its middle gives the direction.
        higher = challenger?.significant ? (interval[0] + interval[1] > 0 ? 'test' : 'control') : null
    } else if (
        control &&
        challenger &&
        controlRate !== null &&
        challengerRate !== null &&
        controlRate !== challengerRate
    ) {
        const top = challengerRate > controlRate ? challenger : control
        higher = top.sum >= SPARSE_EVENTS ? top.key : null
    }
    if (!higher) {
        return null
    }
    // A guardrail whose goal is to decrease is worse for the higher branch, and any other for the lower one.
    return goal === 'decrease' ? higher : higher === 'test' ? 'control' : 'test'
}

export const percent = (fraction: number): string => `${Math.round(fraction * 100)}%`

export const chanceText = (chance: number): string => (chance > 0.99 ? '>99%' : chance < 0.01 ? '<1%' : percent(chance))

/** One sentence on where the test stands, in the order the auto-ship job checks it. */
export function abTestVerdict({
    state,
    shipped,
    maturity,
    leader,
    chanceToWin,
    significant,
    worseGuardrail,
    holdout,
    failed = false,
}: {
    state: ABTestState
    shipped: string | null
    maturity: ReturnType<typeof abTestMaturity> | null
    leader: { key: string; lift: number | null } | null
    chanceToWin: number | null
    significant: boolean
    worseGuardrail: string | null
    holdout: boolean
    /** The primary metric's query failed, which differs from a test with no results yet. */
    failed?: boolean
}): string {
    if (state === 'winner' && shipped) {
        return `${variantLabel(shipped, holdout)} won. New people now get it.`
    }
    if (state !== 'testing') {
        return shipped
            ? `Test stopped. New people now get ${variantLabel(shipped, holdout)}.`
            : "Test stopped, so it won't ship on its own."
    }
    if (failed) {
        return "Couldn't load this test's results. Close the step and open it again to retry."
    }
    const leads =
        leader &&
        `${variantLabel(leader.key, holdout)} leads${leader.lift === null ? '' : ` by +${percent(leader.lift)}`}`
    // The progress bar under the verdict carries the days and people, so the sentence doesn't repeat them.
    if (maturity && !maturity.ready) {
        return leads ? `Too early to call. ${leads} so far.` : 'Too early to call.'
    }
    if (!maturity) {
        return 'No results yet. They show once people reach both branches.'
    }
    if (!leads) {
        return 'No leader yet. It ships when one branch wins.'
    }
    if (worseGuardrail) {
        return `${leads}, but has more ${worseGuardrail.toLowerCase()}. It won't ship while that holds.`
    }
    const chance = chanceToWin === null ? '' : `, ${chanceText(chanceToWin)} chance to win`
    return `${leads}${chance}. ${significant ? 'Ships within the hour.' : 'Ships when confirmed.'}`
}

/** The live split while testing. After a ship, what was tested, when the step still knows it, and who gets what now. */
export function abTestSplitText(
    state: ABTestState | null,
    shipped: string | null,
    holdout: boolean,
    live: Record<string, number>,
    tested?: readonly number[]
): string {
    if (state !== 'testing' && shipped) {
        const now = `Now everyone gets ${variantLabel(shipped, holdout)}.`
        return tested ? `Tested ${tested[0]}/${tested[1]}. ${now}` : now
    }
    return `Control ${live.control ?? 0}%, ${variantLabel('test', holdout)} ${live.test ?? 0}%`
}

/** The experiment of the A/B test a workflow's list row shows a pill for, or null for none. */
export function listedABTestExperimentId(workflow: Pick<HogFlow, 'status' | 'actions'>): number | null {
    // A disabled workflow's test reaches no one, so only live workflows show the pill.
    if (workflow.status !== 'active') {
        return null
    }
    const config = workflow.actions.find((action) => action.type === 'ab_test')?.config
    return config && 'experiment_id' in config && typeof config.experiment_id === 'number' ? config.experiment_id : null
}
