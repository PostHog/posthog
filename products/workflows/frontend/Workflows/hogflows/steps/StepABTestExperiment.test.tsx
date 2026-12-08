import { render, screen, waitFor } from '@testing-library/react'
import { expectLogic } from 'kea-test-utils'

import { dayjs } from 'lib/dayjs'

import { useMocks } from '~/mocks/jest'
import { performQuery } from '~/queries/query'
import { initKeaTests } from '~/test/init'

import { abTestSplitsLogic } from './abTestSplitsLogic'
import { StepABTestExperiment } from './StepABTestExperiment'

jest.mock('~/queries/query', () => ({ performQuery: jest.fn() }))

describe('StepABTestExperiment', () => {
    beforeEach(() => {
        useMocks({
            get: {
                '/api/projects/:team_id/experiments/7/': () => [
                    200,
                    {
                        id: 7,
                        name: 'Welcome email subject',
                        feature_flag: {
                            filters: {
                                multivariate: {
                                    // The flag API keeps variants in any order.
                                    variants: [
                                        { key: 'test', rollout_percentage: 20 },
                                        { key: 'control', rollout_percentage: 80 },
                                    ],
                                },
                            },
                        },
                        metrics: [{ name: 'Signed up', conversion_window: 9, conversion_window_unit: 'day' }],
                    },
                ],
                '/api/projects/:team_id/experiments/9/': () => [503, {}],
                '/api/projects/:team_id/experiments/8/': () => [
                    200,
                    {
                        id: 8,
                        name: 'Welcome email subject',
                        status: 'running',
                        start_date: dayjs().subtract(10, 'day').toISOString(),
                        feature_flag: {},
                        metrics: [{ name: 'Signed up', conversion_window: 1, conversion_window_unit: 'day' }],
                        metrics_secondary: [{ name: 'Bounces' }],
                    },
                ],
            },
        })
        initKeaTests()
    })

    it('shows the split by variant and metric from the experiment, with a link to it, and shares the split with the canvas', async () => {
        abTestSplitsLogic.mount()
        render(<StepABTestExperiment experimentId={7} />)

        expect((await screen.findByText('Welcome email subject')).closest('a')?.getAttribute('href')).toMatch(
            /\/experiments\/7$/
        )
        expect(screen.getByText('Control 80%, Challenger 20%')).toBeTruthy()
        expect(screen.getByText('Signed up, within 9 days')).toBeTruthy()
        expect(abTestSplitsLogic.values.splits[7]).toEqual({ control: 80, test: 20 })
    })

    it('leaves the canvas split unknown when the experiment fails to load', async () => {
        abTestSplitsLogic.mount()

        await expectLogic(abTestSplitsLogic, () => abTestSplitsLogic.actions.loadSplit(9)).toFinishAllListeners()

        expect(abTestSplitsLogic.values.splits[9]).toBeUndefined()
    })

    it('holds back the verdict while a guardrail fails to load', async () => {
        jest.mocked(performQuery).mockImplementation((async (query: { metric: { name: string } }) => {
            if (query.metric.name === 'Bounces') {
                throw new Error('Query timed out')
            }
            return {
                baseline: { key: 'control', number_of_samples: 1500, sum: 100, sum_squares: 100 },
                variant_results: [
                    {
                        key: 'test',
                        number_of_samples: 1500,
                        sum: 150,
                        sum_squares: 150,
                        significant: true,
                        chance_to_win: 0.995,
                    },
                ],
            }
        }) as unknown as typeof performQuery)

        render(<StepABTestExperiment experimentId={8} />)

        expect(
            await screen.findByText('Challenger leads by +50%, >99% chance to win. Ships when confirmed.')
        ).toBeTruthy()
    })

    it('runs the queries the way Experiments does while its synchronous queries are off, keeping metrics out of telemetry', async () => {
        jest.mocked(performQuery).mockResolvedValue({} as never)

        render(<StepABTestExperiment experimentId={8} />)

        await waitFor(() => expect(performQuery).toHaveBeenCalled())
        expect(jest.mocked(performQuery).mock.calls.map((call) => [call[1], call[2]])).toEqual([
            [{ queryTelemetry: 'metadata' }, 'async'],
            [{ queryTelemetry: 'metadata' }, 'async'],
        ])
    })
})
