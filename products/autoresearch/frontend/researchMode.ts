import { dayjs } from 'lib/dayjs'
import { pluralize } from 'lib/utils/strings'

import type {
    AutoresearchPipelineApi,
    AutoresearchPipelineResearchModeEnumApi,
    AutoresearchPipelineResearchModeSourceEnumApi,
    AutoresearchTrainingRunApi,
    AutoresearchTrainingRunVerdictEnumApi,
} from './generated/api.schemas'

export type ResearchMode = AutoresearchPipelineResearchModeEnumApi

type ScheduledPipeline = Pick<
    AutoresearchPipelineApi,
    | 'research_mode'
    | 'research_interval_days'
    | 'training_phase'
    | 'next_research_at'
    | 'research_backoff_failed_runs'
    | 'first_check_expected_at'
>

export const RESEARCH_MODE: Record<
    ResearchMode,
    { label: string; tagType: 'default' | 'highlight' | 'warning'; description: string }
> = {
    search: {
        label: 'Searching',
        tagType: 'default',
        description: 'Each scheduled run is the agent’s full search for a better model.',
    },
    refresh: {
        label: 'Retraining only',
        tagType: 'highlight',
        description:
            'Scheduled runs retrain the live model on fresh data with one experiment, and don’t search for a better model.',
    },
    waiting_for_outcomes: {
        label: 'Waiting for outcomes',
        tagType: 'default',
        description:
            'Nothing more can be learned until the model’s predictions are checked against what people really did. Then the agent searches again.',
    },
    needs_attention: {
        label: 'Needs attention',
        tagType: 'warning',
        description:
            'A problem that training can’t fix, such as a target event that stopped arriving. The model keeps scoring, but its scores may not be reliable.',
    },
}

/** The modes a person can choose, with what each costs. `waiting_for_outcomes` stays listed so the current mode reads, but only the backend sets it. */
export function researchModeOptions(
    iterationsPerRun: number
): { value: ResearchMode; label: string; description: string; disabledReason?: string }[] {
    return [
        {
            value: 'search',
            label: 'Search for a better model',
            description: `The agent’s full search, up to ${pluralize(iterationsPerRun, 'experiment')} per run. Costs a full training run each time.`,
        },
        {
            value: 'refresh',
            label: 'Retrain only',
            description:
                'Retrain the live model on fresh data, with no search. One experiment per run, so it costs less.',
        },
        {
            value: 'needs_attention',
            label: 'Needs attention',
            description: 'No scheduled research until you change this. The model keeps scoring.',
        },
        {
            value: 'waiting_for_outcomes',
            label: 'Wait for outcomes',
            description: 'Set by the agent until real outcomes arrive. PostHog switches back to search on its own.',
            disabledReason: 'Only the agent’s advice, checked against real outcomes, sets this mode',
        },
    ]
}

const SOURCE_LABEL: Record<AutoresearchPipelineResearchModeSourceEnumApi, string> = {
    agent: 'Set from the agent’s advice',
    backend: 'Set by PostHog',
    person: 'Chosen by a person',
}

/** Who set the mode and when, or null for a mode that never changed. */
export function researchModeSetBy(
    pipeline: Pick<AutoresearchPipelineApi, 'research_mode_source' | 'research_mode_changed_at'>
): string | null {
    if (!pipeline.research_mode_source) {
        return null
    }
    const when = pipeline.research_mode_changed_at
        ? ` on ${dayjs(pipeline.research_mode_changed_at).format('MMM D')}`
        : ''
    const hold = pipeline.research_mode_source === 'person' ? '. The agent’s advice doesn’t change it' : ''
    return `${SOURCE_LABEL[pipeline.research_mode_source]}${when}${hold}.`
}

function backoffLine(pipeline: ScheduledPipeline): string {
    return pipeline.research_backoff_failed_runs
        ? ` The last ${pipeline.research_backoff_failed_runs} research runs failed, so the next one waits longer than usual.`
        : ''
}

function dueOn(nextResearchAt: string, now: dayjs.Dayjs): string {
    const next = dayjs(nextResearchAt)
    return next.isAfter(now) ? `on ${next.format('MMM D')}` : 'on the next scoring day'
}

/** One line on when the next scheduled research run starts, by the model's research mode. */
export function researchScheduleLine(pipeline: ScheduledPipeline, now: dayjs.Dayjs = dayjs()): string {
    if (pipeline.research_mode === 'needs_attention') {
        return 'No scheduled research until someone changes the research mode.'
    }
    if (pipeline.research_mode === 'waiting_for_outcomes') {
        if (!pipeline.first_check_expected_at) {
            return 'No scheduled research until the first predictions can be checked against real outcomes.'
        }
        const due = dayjs(pipeline.first_check_expected_at)
        return due.isAfter(now)
            ? `No scheduled research until real outcomes arrive. The first are due on ${due.format('MMM D')}.`
            : 'No scheduled research until real outcomes arrive. The first are due now.'
    }
    if (pipeline.research_interval_days === null || !pipeline.next_research_at) {
        return 'Training starts only when you ask for it.'
    }
    if (pipeline.research_mode === 'refresh') {
        return `Next retrain ${dueOn(pipeline.next_research_at, now)}.${backoffLine(pipeline)}`
    }
    if (pipeline.training_phase === 'explore' && !pipeline.research_backoff_failed_runs) {
        return 'Exploring: training on each scoring day until a run stops improving the model.'
    }
    return `Next research run ${dueOn(pipeline.next_research_at, now)}.${backoffLine(pipeline)}`
}

export const VERDICT_LABEL: Record<AutoresearchTrainingRunVerdictEnumApi, string> = {
    continue: 'Keep searching',
    refresh_only: 'Retrain only',
    wait_for_outcomes: 'Wait for outcomes',
    needs_attention: 'Needs attention',
}

export interface RunVerdict {
    label: string
    reason: string | null
    /** Null for a run that completed before PostHog applied verdicts. */
    applied: boolean | null
    appliedExplanation: string | null
}

/** The agent's advice on a run and whether PostHog acted on it, or null when the agent gave none. */
export function runVerdict(
    run: Pick<AutoresearchTrainingRunApi, 'verdict' | 'verdict_reason' | 'verdict_applied' | 'kickoff_reason'>
): RunVerdict | null {
    if (!run.verdict) {
        return null
    }
    let appliedExplanation: string | null = null
    if (run.verdict_applied === true) {
        appliedExplanation = 'PostHog changed the research mode to follow this advice.'
    } else if (run.verdict_applied === false) {
        // The API does not say why a verdict was not applied. A run the sweep did not start is always advice only.
        appliedExplanation =
            run.kickoff_reason === 'manual' || run.kickoff_reason === null
                ? 'Advice only. A run started by hand doesn’t change the research mode.'
                : 'Not applied, because a person chose the research mode or the run history didn’t support it.'
    }
    return {
        label: VERDICT_LABEL[run.verdict],
        reason: run.verdict_reason,
        applied: run.verdict_applied,
        appliedExplanation,
    }
}
