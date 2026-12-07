import { render, screen } from '@testing-library/react'
import { expectLogic } from 'kea-test-utils'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { abTestSplitsLogic } from './abTestSplitsLogic'
import { StepABTestExperiment } from './StepABTestExperiment'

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
                '/api/projects/:team_id/experiments/8/': () => [503, {}],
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
        expect(screen.getByText('Control: 80%')).toBeTruthy()
        expect(screen.getByText('Challenger: 20%')).toBeTruthy()
        expect(screen.getByText('Signed up, within 9 days')).toBeTruthy()
        expect(abTestSplitsLogic.values.splits[7]).toEqual({ control: 80, test: 20 })
    })

    it('leaves the canvas split unknown when the experiment fails to load', async () => {
        abTestSplitsLogic.mount()

        await expectLogic(abTestSplitsLogic, () => abTestSplitsLogic.actions.loadSplit(8)).toFinishAllListeners()

        expect(abTestSplitsLogic.values.splits[8]).toBeUndefined()
    })
})
