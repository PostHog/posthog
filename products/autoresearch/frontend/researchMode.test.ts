import { dayjs } from 'lib/dayjs'

import type { AutoresearchPipelineApi, AutoresearchTrainingRunApi } from './generated/api.schemas'
import { researchModeSetBy, researchScheduleLine, runVerdict } from './researchMode'

const NOW = dayjs('2026-03-01T12:00:00Z')

const PIPELINE = {
    research_mode: 'search',
    research_interval_days: 7,
    training_phase: 'maintain',
    next_research_at: '2026-03-05T00:00:00Z',
    research_backoff_failed_runs: null,
    first_check_expected_at: null,
} as AutoresearchPipelineApi

describe('researchMode', () => {
    it.each<[string, Partial<AutoresearchPipelineApi>, string]>([
        ['search in maintain', {}, 'Next research run on Mar 5.'],
        [
            'search in explore',
            { training_phase: 'explore' },
            'Exploring: training on each scoring day until a run stops improving the model.',
        ],
        [
            'search backing off in explore',
            { training_phase: 'explore', research_backoff_failed_runs: 3 },
            'Next research run on Mar 5. The last 3 research runs failed, so the next one waits longer than usual.',
        ],
        [
            'search on a due date',
            { next_research_at: '2026-03-01T00:00:00Z' },
            'Next research run on the next scoring day.',
        ],
        [
            'search with no schedule',
            { research_interval_days: null, next_research_at: null },
            'Training starts only when you ask for it.',
        ],
        ['refresh in explore', { research_mode: 'refresh', training_phase: 'explore' }, 'Next retrain on Mar 5.'],
        [
            'refresh backing off',
            { research_mode: 'refresh', research_backoff_failed_runs: 2 },
            'Next retrain on Mar 5. The last 2 research runs failed, so the next one waits longer than usual.',
        ],
        [
            'waiting with a due first check',
            {
                research_mode: 'waiting_for_outcomes',
                next_research_at: null,
                first_check_expected_at: '2026-03-09T01:00:00Z',
            },
            'No scheduled research until real outcomes arrive. The first are due on Mar 9.',
        ],
        [
            'waiting before the first scoring run',
            { research_mode: 'waiting_for_outcomes', next_research_at: null },
            'No scheduled research until the first predictions can be checked against real outcomes.',
        ],
        [
            'needs attention',
            { research_mode: 'needs_attention', next_research_at: null },
            'No scheduled research until someone changes the research mode.',
        ],
    ])('schedule line for %s', (_name, overrides, expected) => {
        expect(researchScheduleLine({ ...PIPELINE, ...overrides }, NOW)).toEqual(expected)
    })

    it.each<[string, Partial<AutoresearchPipelineApi>, string | null]>([
        ['a mode that never changed', { research_mode_source: null, research_mode_changed_at: null }, null],
        [
            'an agent verdict',
            { research_mode_source: 'agent', research_mode_changed_at: '2026-02-20T09:00:00Z' },
            'Set from the agent’s advice on Feb 20.',
        ],
        [
            'a person hold',
            { research_mode_source: 'person', research_mode_changed_at: '2026-02-20T09:00:00Z' },
            'Chosen by a person on Feb 20. The agent’s advice doesn’t change it.',
        ],
    ])('set by line for %s', (_name, overrides, expected) => {
        expect(researchModeSetBy({ ...PIPELINE, ...overrides })).toEqual(expected)
    })

    it.each<
        [
            string,
            Partial<AutoresearchTrainingRunApi>,
            { applied: boolean | null; appliedExplanation: string | null } | null,
        ]
    >([
        ['no verdict', { verdict: null }, null],
        [
            'an applied verdict',
            { verdict: 'refresh_only', verdict_applied: true, kickoff_reason: 'scheduled' },
            { applied: true, appliedExplanation: 'PostHog changed the research mode to follow this advice.' },
        ],
        [
            'a manual run',
            { verdict: 'needs_attention', verdict_applied: false, kickoff_reason: 'manual' },
            {
                applied: false,
                appliedExplanation: 'Advice only. A run started by hand doesn’t change the research mode.',
            },
        ],
        [
            'an unsupported scheduled verdict',
            { verdict: 'refresh_only', verdict_applied: false, kickoff_reason: 'scheduled' },
            {
                applied: false,
                appliedExplanation:
                    'Not applied, because a person chose the research mode or the run history didn’t support it.',
            },
        ],
        [
            'a run from before verdicts were applied',
            { verdict: 'continue', verdict_applied: null, kickoff_reason: 'explore' },
            { applied: null, appliedExplanation: null },
        ],
    ])('verdict for %s', (_name, overrides, expected) => {
        const verdict = runVerdict({
            verdict: null,
            verdict_reason: null,
            verdict_applied: null,
            kickoff_reason: null,
            ...overrides,
        })
        expect(verdict && { applied: verdict.applied, appliedExplanation: verdict.appliedExplanation }).toEqual(
            expected
        )
    })
})
