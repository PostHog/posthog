import { render, screen } from '@testing-library/react'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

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
                                    variants: [
                                        { key: 'control', rollout_percentage: 80 },
                                        { key: 'test', rollout_percentage: 20 },
                                    ],
                                },
                            },
                        },
                        metrics: [{ name: 'Signed up', conversion_window: 9, conversion_window_unit: 'day' }],
                    },
                ],
            },
        })
        initKeaTests()
    })

    it('shows the split and metric from the experiment, with a link to it', async () => {
        render(<StepABTestExperiment experimentId={7} />)

        expect((await screen.findByText('Welcome email subject')).closest('a')?.getAttribute('href')).toMatch(
            /\/experiments\/7$/
        )
        expect(screen.getByText('Control: 80%')).toBeTruthy()
        expect(screen.getByText('Challenger: 20%')).toBeTruthy()
        expect(screen.getByText('Signed up, within 9 days')).toBeTruthy()
    })
})
