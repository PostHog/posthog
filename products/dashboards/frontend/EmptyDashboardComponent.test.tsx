import '@testing-library/jest-dom'

import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { BindLogic } from 'kea'

import { dashboardLogic } from 'scenes/dashboard/dashboardLogic'
import { maxGlobalLogic } from 'scenes/max/maxGlobalLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { AccessControlLevel, DashboardType, SidePanelTab } from '~/types'

import { addInsightToDashboardLogic } from './addInsightToDashboardModalLogic'
import { EmptyDashboardComponent } from './EmptyDashboardComponent'

const MOCK_DASHBOARD: DashboardType = {
    id: 5,
    name: 'Test Dashboard',
    description: 'A test dashboard',
    pinned: false,
    tiles: [],
    tags: [],
    created_at: '2020-01-01T00:00:00Z',
    created_by: {
        type: 'human',
        id: 1,
        first_name: 'Test',
        last_name: 'User',
        email: 'test@posthog.com',
        uuid: 'abc',
        distinct_id: 'test-distinct-id',
    },
    last_accessed_at: '2020-01-01T00:00:00Z',
    is_shared: false,
    deleted: false,
    creation_mode: 'default',
    user_access_level: AccessControlLevel.Editor,
    filters: {},
    variables: {},
}

describe('EmptyDashboardComponent', () => {
    beforeEach(() => {
        localStorage.clear()
        sessionStorage.clear()
        useMocks({
            post: {
                '/api/environments/:team_id/query/': () => [200, { results: [] }],
            },
        })
        initKeaTests()
        maxGlobalLogic.mount()
    })

    afterEach(() => {
        cleanup()
    })

    function renderEmptyState(opts: { canEdit?: boolean; userAccessLevel?: AccessControlLevel } = {}): {
        logic: ReturnType<typeof dashboardLogic.build>
    } {
        const { canEdit = true, userAccessLevel = AccessControlLevel.Editor } = opts
        const dashboard = { ...MOCK_DASHBOARD, user_access_level: userAccessLevel }

        const logic = dashboardLogic({ id: dashboard.id, dashboard })
        logic.mount()

        render(
            <BindLogic logic={dashboardLogic} props={{ id: dashboard.id, dashboard }}>
                <EmptyDashboardComponent loading={false} canEdit={canEdit} />
            </BindLogic>
        )

        return { logic }
    }

    it('reserves space for dashboard controls while loading', () => {
        render(<EmptyDashboardComponent loading canEdit />)

        expect(document.querySelector('[data-attr="dashboard-loading-controls"]')).toBeInTheDocument()
    })

    it('offers only adding a chart or starting with a prompt', () => {
        const { logic } = renderEmptyState()

        expect(screen.getByText('Every great dashboard starts with one tile')).toBeInTheDocument()
        expect(screen.getByText('Add a chart')).toBeInTheDocument()
        expect(screen.getByText('Start with a prompt')).toBeInTheDocument()
        expect(screen.queryByText('Write SQL')).not.toBeInTheDocument()
        expect(screen.queryByText('Build it myself')).not.toBeInTheDocument()
        expect(screen.queryByText('or View Web Analytics')).not.toBeInTheDocument()
        expect(screen.queryByText('What do you want to learn?')).not.toBeInTheDocument()

        logic.unmount()
    })

    it('opens the insight picker when Add a chart is clicked', async () => {
        const { logic } = renderEmptyState()

        await userEvent.click(document.querySelector('[data-attr="dashboard-add-graph-header"]')!)

        expect(addInsightToDashboardLogic.values.addInsightToDashboardModalVisible).toBe(true)

        logic.unmount()
    })

    it('opens PostHog AI when Start with a prompt is clicked', async () => {
        const { logic } = renderEmptyState()

        await userEvent.click(screen.getByText('Start with a prompt'))

        expect(sidePanelStateLogic.values.selectedTab).toBe(SidePanelTab.Max)

        logic.unmount()
    })

    it.each([
        { canEdit: false, userAccessLevel: AccessControlLevel.Editor },
        { canEdit: true, userAccessLevel: AccessControlLevel.Viewer },
    ])('disables creation with canEdit=$canEdit and access=$userAccessLevel', async (opts) => {
        const { logic } = renderEmptyState(opts)

        expect(document.querySelector('[data-attr="dashboard-add-graph-header"]')).toHaveAttribute(
            'aria-disabled',
            'true'
        )
        expect(document.querySelector('[data-attr="dashboard-start-with-ai"]')).toHaveAttribute('aria-disabled', 'true')

        logic.unmount()
    })
})
