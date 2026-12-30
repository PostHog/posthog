import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { cleanup, render, screen, waitFor } from '@testing-library/react'

import { teamLogic } from 'scenes/teamLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { TeamType } from '~/types'

import { InsightEmptyState } from './EmptyStates'

describe('EmptyStates', () => {
    describe('<InsightEmptyState />', () => {
        beforeEach(() => {
            initKeaTests()
            useMocks({
                get: {
                    '/api/projects/:projectId/tasks/': { count: 0, results: [] },
                },
            })
        })

        const mountWithTeam = (overrides: Partial<TeamType>): void => {
            teamLogic.mount()
            teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, ...overrides })
        }

        afterEach(() => {
            cleanup()
        })

        const renderSampleTable = (): void => {
            mountWithTeam({ ingested_event: false, is_demo: false })
            render(
                <InsightEmptyState
                    sampleDataVariant="table"
                    sampleTable={{ header: ['Event'], rows: [['Pageview']] }}
                />
            )
        }

        it('explains why the table shows sample rows without requiring a hover', async () => {
            renderSampleTable()

            const row = await screen.findByText('Pageview')
            expect(row).toBeVisible()
            expect(row.closest('[inert]')).not.toBeNull()
            const notice = await screen.findByText('No events received yet. Send a test event from your app.')
            expect(notice).toBeVisible()
            expect(notice.closest('[inert]')).toBeNull()
        })

        it.each([
            { run: { status: 'in_progress' }, action: 'Installing PostHog...' },
            { run: { output: { pr_url: 'https://example.com/setup' } }, action: 'Merge setup PR' },
        ])('keeps the setup step "$action" instead of asking for a test event', async ({ run, action }) => {
            useMocks({
                get: {
                    '/api/projects/:projectId/tasks/': { count: 1, results: [{ latest_run: run }] },
                },
            })
            renderSampleTable()

            expect(await screen.findByText(action)).toBeVisible()
            expect(screen.getByText('No events received yet.')).toBeVisible()
            expect(screen.queryByText(/Send a test event/)).not.toBeInTheDocument()
        })

        it.each([
            {
                name: 'sample data before any events were ingested',
                team: { ingested_event: false, is_demo: false },
                props: {},
                expectSampleData: true,
            },
            {
                name: 'the regular empty state once events were ingested',
                team: { ingested_event: true, is_demo: false },
                props: {},
                expectSampleData: false,
            },
            {
                name: 'the regular empty state in demo projects',
                team: { ingested_event: false, is_demo: true },
                props: {},
                expectSampleData: false,
            },
            {
                name: 'custom copy over sample data when no variant was passed',
                team: { ingested_event: false, is_demo: false },
                props: { heading: 'No revenue data' },
                expectSampleData: false,
            },
            {
                name: 'sample data over custom copy when a variant explicitly opted in',
                team: { ingested_event: false, is_demo: false },
                props: { heading: 'No rows', sampleDataVariant: 'table' as const },
                expectSampleData: true,
            },
            {
                name: 'the regular empty state when the call site opted out',
                team: { ingested_event: false, is_demo: false },
                props: { sampleDataVariant: null },
                expectSampleData: false,
            },
        ])('renders $name', async ({ team, props, expectSampleData }) => {
            mountWithTeam(team)
            const { container } = render(<InsightEmptyState {...props} />)

            await waitFor(() =>
                expect(!!container.querySelector('[data-attr="insight-sample-data-state"]')).toBe(expectSampleData)
            )
            expect(!!container.querySelector('[data-attr="insight-empty-state"]')).toBe(!expectSampleData)
        })
    })
})
