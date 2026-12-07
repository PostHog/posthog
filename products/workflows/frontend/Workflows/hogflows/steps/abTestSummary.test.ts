import type { ExperimentApi } from 'products/experiments/frontend/generated/api.schemas'

import type { HogFlow } from '../types'
import {
    abTestMaturity,
    abTestSplitText,
    abTestState,
    abTestVerdict,
    guardrailWorseFor,
    leadingVariant,
    listedABTestExperimentId,
    maturityCaption,
} from './abTestSummary'

const experiment = (status: string, conclusion: string | null, split: [number, number]): ExperimentApi =>
    ({
        start_date: status === 'draft' ? null : '2026-12-01',
        status,
        conclusion,
        feature_flag: {
            filters: {
                multivariate: {
                    variants: [
                        { key: 'control', rollout_percentage: split[0] },
                        { key: 'test', rollout_percentage: split[1] },
                    ],
                },
            },
        },
    }) as unknown as ExperimentApi

describe('abTestSummary', () => {
    test.each([
        ['a draft', experiment('draft', null, [50, 50]), null],
        ['a running test', experiment('running', null, [50, 50]), 'testing'],
        ['a paused test, which the job skips', experiment('paused', null, [50, 50]), 'stopped'],
        ['a shipped challenger', experiment('stopped', 'won', [0, 100]), 'winner'],
        ['a shipped control', experiment('stopped', 'lost', [100, 0]), 'winner'],
        ['a stop', experiment('stopped', 'stopped_early', [100, 0]), 'stopped'],
        ['a win ended in Experiments without a ship', experiment('stopped', 'won', [50, 50]), 'stopped'],
    ])('state of %s', (_name, value, expected) => {
        expect(abTestState(value)).toBe(expected)
    })

    test.each([
        ['the challenger leads', 100, 10, 100, 15, { key: 'test', lift: 0.5 }],
        ['control leads', 100, 20, 200, 20, { key: 'control', lift: 1 }],
        ['no exposures yet', 0, 0, 100, 5, null],
        ['no conversions on the trailing side', 100, 0, 100, 5, { key: 'test', lift: null }],
        ['a tie', 100, 5, 100, 5, null],
    ])('%s', (_name, controlSamples, controlSum, testSamples, testSum, expected) => {
        const leader = leadingVariant(
            { key: 'control', number_of_samples: controlSamples, sum: controlSum },
            { key: 'test', number_of_samples: testSamples, sum: testSum }
        )
        expect(
            leader && { key: leader.key, lift: leader.lift === null ? null : Number(leader.lift.toFixed(6)) }
        ).toEqual(expected)
    })

    test.each([
        ['day 4 of the weekly floor', 4.5, 1, 210, { days: 4, targetDays: 7, targetPeople: 100, ready: false }],
        ['the early floor at 1,000 judged', 1.5, 1, 1200, { days: 1, targetDays: 1, targetPeople: 1000, ready: true }],
        [
            'a judging window longer than the floor',
            8,
            10,
            300,
            { days: 8, targetDays: 10, targetPeople: 100, ready: false },
        ],
        ['too few judged after a week', 9, 1, 99, { days: 9, targetDays: 7, targetPeople: 100, ready: false }],
        [
            'a judging window of a day and a half',
            1.6,
            1.5,
            1200,
            { days: 1, targetDays: 2, targetPeople: 1000, ready: true },
        ],
    ])('maturity on %s', (_name, ageDays, judgingDays, judged, expected) => {
        expect(abTestMaturity(ageDays, judgingDays, judged)).toMatchObject(expected)
    })

    const leading = { key: 'test', lift: 0.3732 }
    const base = {
        shipped: 'test',
        maturity: abTestMaturity(8, 1, 500),
        leader: leading,
        chanceToWin: 0.995,
        significant: true,
        worseGuardrail: null,
        holdout: false,
    }
    test.each([
        [
            'too early',
            { state: 'testing', maturity: abTestMaturity(4, 1, 210) },
            'Too early to call. Challenger leads by +37% so far.',
        ],
        [
            'a confirmed leader',
            { state: 'testing' },
            'Challenger leads by +37%, >99% chance to win. Ships within the hour.',
        ],
        [
            'an unconfirmed leader',
            { state: 'testing', significant: false, chanceToWin: 0.8 },
            'Challenger leads by +37%, 80% chance to win. Ships when confirmed.',
        ],
        [
            'a worse guardrail',
            { state: 'testing', worseGuardrail: 'Bounces' },
            "Challenger leads by +37%, but has more bounces. It won't ship while that holds.",
        ],
        ['a holdout that won', { state: 'winner', holdout: true }, 'Holdout won. New people now get it.'],
        [
            'no results yet',
            { state: 'testing', maturity: null, leader: null },
            'No results yet. They show once people reach both branches.',
        ],
        [
            'results that failed to load',
            { state: 'testing', maturity: null, leader: null, failed: true },
            "Couldn't load this test's results. Close the step and open it again to retry.",
        ],
        ['a stopped test', { state: 'stopped', shipped: 'control' }, 'Test stopped. New people now get Control.'],
        [
            'a test ended without a ship',
            { state: 'stopped', shipped: null },
            "Test stopped, so it won't ship on its own.",
        ],
    ] as const)('verdict for %s', (_name, overrides, expected) => {
        expect(abTestVerdict({ ...base, ...overrides })).toBe(expected)
    })

    const arm = (
        key: string,
        sum: number,
        delta?: object
    ): { key: string; number_of_samples: number; sum: number } => ({
        key,
        number_of_samples: 1500,
        sum,
        ...delta,
    })
    test.each([
        ['higher for the challenger', 'decrease', 50, { significant: true, credible_interval: [0.1, 0.3] }, 'test'],
        ['higher for control', 'decrease', 50, { significant: true, credible_interval: [-0.3, -0.1] }, 'control'],
        ['not significant', 'decrease', 50, { significant: false, credible_interval: [-0.1, 0.3] }, null],
        [
            'decisive while its interval crosses zero',
            'decrease',
            50,
            { significant: true, credible_interval: [-0.02, 0.32] },
            'test',
        ],
        [
            'to raise, and higher for the challenger',
            'increase',
            50,
            { significant: true, credible_interval: [0.1, 0.3] },
            'control',
        ],
        ['too sparse to test, with 5 events on the higher side', 'decrease', 5, { credible_interval: null }, 'test'],
        ['too sparse to test, with 4 events on the higher side', 'decrease', 4, { credible_interval: null }, null],
    ])('a guardrail %s', (_name, goal, testSum, delta, expected) => {
        expect(guardrailWorseFor(arm('control', 0), arm('test', testSum, delta), goal)).toBe(expected)
    })

    test.each([
        ['testing', 'testing', null, undefined, 'Control 50%, Challenger 50%'],
        [
            'a ship that knows the tested split',
            'winner',
            'test',
            [80, 20],
            'Tested 80/20. Now everyone gets Challenger.',
        ],
        ['a ship without it', 'winner', 'test', undefined, 'Now everyone gets Challenger.'],
        ['a stop', 'stopped', 'control', [50, 50], 'Tested 50/50. Now everyone gets Control.'],
        ['an end that left the flag split', 'stopped', null, [50, 50], 'Control 50%, Challenger 50%'],
    ] as const)('split text for %s', (_name, state, shipped, tested, expected) => {
        expect(abTestSplitText(state, shipped, false, { control: 50, test: 50 }, tested)).toBe(expected)
    })

    test.each([
        ['under the floor', 3.2, 43, 'Day 3 of 7, 43 of 100 people judged per branch'],
        ['past the days but short of people', 9.5, 43, '9 days in, 43 of 100 people judged per branch'],
        ['ready', 10.2, 1215, '10 days in, 1,215 people judged per branch. Enough to call.'],
    ])('caption %s', (_name, ageDays, judged, expected) => {
        expect(maturityCaption(abTestMaturity(ageDays, 1, judged))).toBe(expected)
    })

    test.each([
        ['an active workflow with a published test', 'active', { experiment_id: 7 }, 7],
        ['a disabled workflow with a published test', 'draft', { experiment_id: 7 }, null],
        ['an active workflow with an unpublished test', 'active', { arms: [] }, null],
    ])('list pill for %s', (_name, status, config, expected) => {
        const workflow = { status, actions: [{ type: 'ab_test', config }] } as unknown as HogFlow
        expect(listedABTestExperimentId(workflow)).toBe(expected)
    })
})
