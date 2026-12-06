/* oxlint-disable react-hooks/rules-of-hooks -- useMocks is a test helper, not a React hook */
import '@testing-library/jest-dom'

jest.mock('./SpacePage', () => ({
    SpacePage: () => <div data-attr="space-page-stub" />,
}))

import { cleanup, render, screen, waitFor, within } from '@testing-library/react'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { type SpaceApi, SpaceSetupStatusEnumApi } from 'products/signals/frontend/generated/api.schemas'

import { SPACES_LABEL } from '../inbox/types'
import { LazySpacePage } from './LazySpacePage'
import { LazySpacesList } from './LazySpacesList'

const SPACE_UUID = '11111111-1111-4111-8111-111111111111'

const MOCK_SPACE: SpaceApi = {
    id: SPACE_UUID,
    name: 'Checkout',
    description: 'Cart and payment flow.',
    collection_id: '33333333-3333-4333-8333-333333333333',
    collection_path: 'Checkout',
    context_notebook_short_id: 'nb-1',
    goals: [],
    counts: { open_reports: 2, scouts: 1, open_specs: 1 },
    created_by: null,
    created_at: '2026-12-01T10:00:00Z',
    updated_at: '2026-12-04T15:00:00Z',
}

const BOTH_FLAGS_ON = {
    [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
    [FEATURE_FLAGS.SELF_DRIVING_QUILL_UI]: 'test',
    [FEATURE_FLAGS.SELF_DRIVING_SPACES]: true,
}

describe('On-demand space views', () => {
    beforeEach(() => {
        initKeaTests()
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([], BOTH_FLAGS_ON)
    })

    afterEach(() => {
        cleanup()
    })

    it('loads SpacesList on demand after showing its loading region', async () => {
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/': () => [
                    200,
                    { count: 1, next: null, previous: null, results: [MOCK_SPACE] },
                ],
                '/api/projects/:team_id/signals/spaces/setup/': () => [
                    200,
                    { status: SpaceSetupStatusEnumApi.None, run_id: null, space_id: null },
                ],
            },
        })

        render(<LazySpacesList />)

        const loadingRegion = screen.getByLabelText(`Loading ${SPACES_LABEL}`)
        expect(loadingRegion).toHaveAttribute('aria-busy', 'true')

        await waitFor(() => {
            expect(screen.getByText(MOCK_SPACE.name)).toBeInTheDocument()
        })
        expect(screen.queryByLabelText(`Loading ${SPACES_LABEL}`)).not.toBeInTheDocument()
    })

    it('fetches the space without waiting for SpacePage while showing a link-free loading region', async () => {
        const spaceRetrieveIds: string[] = []
        useMocks({
            get: {
                '/api/projects/:team_id/signals/spaces/:id/': ({ params }) => {
                    spaceRetrieveIds.push(String(params.id))
                    return [200, MOCK_SPACE]
                },
            },
        })

        const { container } = render(<LazySpacePage spaceId={SPACE_UUID} />)

        const loadingRegion = screen.getByLabelText('Loading space')
        expect(loadingRegion).toHaveAttribute('aria-busy', 'true')
        expect(within(loadingRegion).queryByRole('link')).not.toBeInTheDocument()

        await waitFor(() => {
            expect(container.querySelector('[data-attr="space-page-stub"]')).not.toBeNull()
            expect(spaceRetrieveIds).toEqual([SPACE_UUID])
        })
    })
})
