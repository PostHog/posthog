import { MOCK_TEAM_ID } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, waitFor } from '@testing-library/react'
import { Provider } from 'kea'
import { router } from 'kea-router'

import { urls } from 'scenes/urls'

import { recordRequests, useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { FeatureFlagForm } from './FeatureFlagForm'

jest.mock('lib/components/AutoSizer', () => ({
    AutoSizer: ({ renderProp }: { renderProp: (size: { height: number; width: number }) => React.ReactNode }) =>
        renderProp({ height: 400, width: 400 }),
}))

describe('FeatureFlagForm', () => {
    afterEach(() => {
        cleanup()
    })

    it('creates a flag with the typed key and rollout', async () => {
        const create = recordRequests([201, { id: 5, key: 'checkout-redesign' }])
        useMocks({ post: { '/api/projects/:team_id/feature_flags/': create.handler } })
        initKeaTests()
        router.actions.push(urls.featureFlag('new'))

        const { container } = render(
            <Provider>
                <FeatureFlagForm id="new" />
            </Provider>
        )
        fireEvent.change(container.querySelector('input[data-attr="feature-flag-key"]')!, {
            target: { value: 'checkout-redesign' },
        })
        fireEvent.change(container.querySelector('input[data-attr="rollout-percentage"]')!, {
            target: { value: '100' },
        })
        fireEvent.click(container.querySelector('[data-attr="save-feature-flag"]')!)

        await waitFor(() =>
            expect(create.requests).toEqual([
                {
                    method: 'POST',
                    path: `/api/projects/${MOCK_TEAM_ID}/feature_flags/`,
                    body: expect.objectContaining({
                        key: 'checkout-redesign',
                        filters: expect.objectContaining({
                            groups: [expect.objectContaining({ rollout_percentage: 100 })],
                        }),
                    }),
                },
            ])
        )
    })
})
