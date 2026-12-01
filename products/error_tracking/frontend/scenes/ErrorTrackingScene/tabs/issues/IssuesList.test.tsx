import '@testing-library/jest-dom'

import { act, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { BindLogic, Provider } from 'kea'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { useMocks } from '~/mocks/jest'
import { ErrorTrackingIssue, ErrorTrackingQuery } from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'

import { issueFiltersLogic } from '../../../../components/IssueFilters/issueFiltersLogic'
import { issueQueryOptionsLogic } from '../../../../components/IssueQueryOptions/issueQueryOptionsLogic'
import { ERROR_TRACKING_SCENE_LOGIC_KEY } from '../../errorTrackingSceneLogic'
import { IssuesList } from './IssuesList'

const ISSUE: ErrorTrackingIssue = {
    id: 'issue-1',
    name: 'Checkout timed out',
    description: 'The request did not complete',
    status: 'active',
    assignee: null,
    library: 'web',
    first_seen: '2025-01-01T10:00:00Z',
    last_seen: '2025-01-01T10:00:00Z',
    aggregations: { occurrences: 10, sessions: 3, users: 2, volume_buckets: [] },
}

const ISSUE_FILTER_PROPS = { logicKey: ERROR_TRACKING_SCENE_LOGIC_KEY }

function renderIssuesList(): void {
    render(
        <Provider>
            <BindLogic logic={issueFiltersLogic} props={ISSUE_FILTER_PROPS}>
                <BindLogic logic={issueQueryOptionsLogic} props={ISSUE_FILTER_PROPS}>
                    <IssuesList />
                </BindLogic>
            </BindLogic>
        </Provider>
    )
}

describe('IssuesList', () => {
    beforeEach(() => {
        window.PointerEvent ??= class extends MouseEvent {} as typeof window.PointerEvent
        useMocks({
            get: {
                '/api/environments/:team_id/error_tracking/spike_events/': { results: [] },
                '/api/environments/:team_id/quick_filters/': { results: [] },
                '/api/environments/:team_id/error_tracking/issues/tag_definitions/': { results: [] },
            },
            post: {
                '/api/environments/:team_id/query/ErrorTrackingQuery/': async ({ request }) => {
                    const { query } = (await request.json()) as { query: ErrorTrackingQuery }
                    if (query.status === 'resolved') {
                        return { results: [{ ...ISSUE, id: 'issue-3', name: 'Resolved issue', status: 'resolved' }] }
                    }
                    if (query.offset === 1) {
                        return {
                            results: [{ ...ISSUE, id: 'issue-2', name: 'Invalid shipping address' }],
                            hasMore: false,
                        }
                    }
                    return { results: [ISSUE], hasMore: true }
                },
            },
        })
        initKeaTests()
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.TODAY_RAIL_NAV]: true })
    })

    it('appends results without losing selection and clears it when the issue filter changes', async () => {
        renderIssuesList()
        const user = userEvent.setup()

        await user.click(await screen.findByLabelText('Select Checkout timed out'))
        await user.click(screen.getByText('Load more'))

        expect(await screen.findByText('Invalid shipping address')).toBeVisible()
        expect(screen.getByLabelText('Select Checkout timed out')).toBeChecked()
        expect(screen.getByText('Open all')).toBeVisible()
        expect(screen.queryByText('Load more')).not.toBeInTheDocument()

        act(() => issueQueryOptionsLogic(ISSUE_FILTER_PROPS).actions.setStatus('resolved'))

        expect(await screen.findByText('Resolved issue')).toBeVisible()
        expect(screen.queryByText('Checkout timed out')).not.toBeInTheDocument()
        expect(screen.queryByText('Open all')).not.toBeInTheDocument()
    })
})
