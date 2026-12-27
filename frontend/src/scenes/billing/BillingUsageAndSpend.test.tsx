import { MOCK_DEFAULT_TEAM, MOCK_ORGANIZATION_ID } from 'lib/api.mock'

/* oxlint-disable react-hooks/rules-of-hooks -- useMocks is a test helper, not a React hook */
import '@testing-library/jest-dom'

import { cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Provider } from 'kea'
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import { ToastContainer } from 'react-toastify'

import { ensureJsdom } from '@posthog/quill-charts/testing'

import { dayjs } from 'lib/dayjs'
import { billingLogic } from 'lib/logic/billing/billingLogic'
import { urls } from 'scenes/urls'

import { billingJson } from '~/mocks/fixtures/_billing'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import type { AppContext } from '~/types'

import { BillingSpendView } from './BillingSpendView'
import { BillingUsage } from './BillingUsage'

type Kind = 'usage' | 'spend'
type Answer = [number, unknown]

const EVENTS = 'event_count_in_period'
const DELETED_TEAM_ID = 424242
const DATE = /^\d{4}-\d{2}-\d{2}$/
const DATES = ['2026-08-01', '2026-08-02', '2026-08-03']
const TEAM_ID = String(MOCK_DEFAULT_TEAM.id)

const PAGES: Record<Kind, () => JSX.Element> = { usage: BillingUsage, spend: BillingSpendView }

const timeseries = (results: unknown[]): Answer => [200, { count: results.length, next: null, previous: null, results }]

const byProduct = (): Answer =>
    timeseries([
        { id: 1, label: 'Events', data: [10, 20, 30], dates: DATES, breakdown_type: 'type', breakdown_value: EVENTS },
        {
            id: 2,
            label: 'Recordings',
            data: [1, 2, 3],
            dates: DATES,
            breakdown_type: 'type',
            breakdown_value: 'recording_count_in_period',
        },
    ])

const byProject = (): Answer =>
    timeseries([
        {
            id: 1,
            label: `Events - ${MOCK_DEFAULT_TEAM.name}`,
            data: [8, 16, 24],
            dates: DATES,
            breakdown_type: 'multiple',
            breakdown_value: [EVENTS, TEAM_ID],
        },
        {
            id: 2,
            label: 'All other projects',
            data: [2, 4, 6],
            dates: DATES,
            breakdown_type: 'multiple',
            breakdown_value: [EVENTS, 'other'],
        },
    ])

const refusal = (code: string, detail: string): Answer => [400, { type: 'validation_error', code, detail, attr: null }]

const answerByBreakdown = (params: URLSearchParams): Answer =>
    params.get('breakdowns')?.includes('team') ? byProject() : byProduct()

describe('Billing usage and spend pages', () => {
    let reads: URLSearchParams[]
    const originalAppContext = window.POSTHOG_APP_CONTEXT

    // The live project and one deleted since billing reported its usage.
    const projects: Answer = [
        200,
        {
            count: 2,
            next: null,
            previous: null,
            results: [
                { id: MOCK_DEFAULT_TEAM.id, name: MOCK_DEFAULT_TEAM.name, deleted: false },
                { id: DELETED_TEAM_ID, name: null, deleted: true },
            ],
        },
    ]

    const mocks = (
        kind: Kind,
        answer: (params: URLSearchParams) => Answer = answerByBreakdown,
        projectsAnswer: () => Answer | Promise<Answer> = () => projects
    ): Parameters<typeof useMocks>[0] => ({
        get: {
            '/api/organizations/:organization_id/billing/': () => [200, billingJson],
            [`/api/organizations/${MOCK_ORGANIZATION_ID}/billing/projects/`]: projectsAnswer,
            [`/api/organizations/${MOCK_ORGANIZATION_ID}/billing/${kind}/timeseries/`]: ({ request }) => {
                const params = new URL(request.url).searchParams
                reads.push(params)
                return answer(params)
            },
        },
    })

    const renderPage = async (kind: Kind): Promise<void> => {
        billingLogic.mount()
        await expectLogic(billingLogic, () => billingLogic.actions.loadBilling()).toFinishAllListeners()
        const Page = PAGES[kind]
        render(
            <Provider>
                <Page />
                <ToastContainer />
            </Provider>
        )
    }

    const pickProjects = async (kind: Kind, option: string): Promise<void> => {
        await userEvent.click(screen.getByTestId(`billing-${kind}-projects`))
        await userEvent.click(await screen.findByText(option))
        await userEvent.keyboard('{Escape}')
    }

    const exportMenuItems = async (): Promise<string[]> => {
        await userEvent.click(screen.getByText('Export CSV'))
        const items = await screen.findAllByRole('menuitem')
        const labels = items.map((item) => item.textContent ?? '')
        await userEvent.keyboard('{Escape}')
        return labels
    }

    beforeEach(() => {
        ensureJsdom()
        initKeaTests()
        // The export menu needs editor access to exports, which the app context carries.
        window.POSTHOG_APP_CONTEXT = {
            ...originalAppContext,
            resource_access_control: { ...originalAppContext?.resource_access_control, export: 'editor' },
        } as AppContext
        reads = []
    })

    afterEach(() => {
        cleanup()
        window.POSTHOG_APP_CONTEXT = originalAppContext
    })

    it.each(['usage', 'spend'] as Kind[])(
        'the %s page reads the period in one request by product and offers the whole export',
        async (kind) => {
            useMocks(mocks(kind))
            // A shared link's filters load the page a second time on arrival, on top of the mount
            const sharedFrom = dayjs().subtract(30, 'day').format('YYYY-MM-DD')
            router.actions.push(urls.organizationBillingSection(kind), { date_from: sharedFrom })
            await renderPage(kind)

            expect(await screen.findByText('Recordings')).toBeInTheDocument()
            expect(screen.getAllByText('Events').length).toBeGreaterThan(0)
            expect(reads).toHaveLength(1)
            const [params] = reads
            expect(params.get('breakdowns')).toBe('["type"]')
            expect(params.get('start_date')).toBe(sharedFrom)
            expect(params.get('end_date')).toMatch(DATE)
            expect(params.get('team_ids')).toBeNull()
            expect(params.get('top_projects')).toBeNull()

            expect(await exportMenuItems()).toEqual(['All projects in this period'])
        }
    )

    it('holds the project filter while its list loads, then offers every project with usage', async () => {
        let finishProjects!: () => void
        const projectsLoaded = new Promise<void>((resolve) => {
            finishProjects = resolve
        })
        useMocks(
            mocks('usage', answerByBreakdown, async () => {
                await projectsLoaded
                return projects
            })
        )
        await renderPage('usage')

        expect(await screen.findByPlaceholderText('Loading projects…')).toBeDisabled()

        finishProjects()
        await waitFor(() => expect(screen.queryByPlaceholderText('Loading projects…')).toBeNull())
        await userEvent.click(document.querySelector('[data-attr="billing-usage-projects"]') as HTMLElement)
        expect(await screen.findByText(`ID: ${DELETED_TEAM_ID} (deleted)`)).toBeInTheDocument()
        expect(screen.getByText(MOCK_DEFAULT_TEAM.name)).toBeInTheDocument()
    })

    it.each(['usage', 'spend'] as Kind[])(
        'a project selection on the %s page narrows the request and names the export, until it covers every project',
        async (kind) => {
            useMocks(mocks(kind))
            await renderPage(kind)
            await screen.findByText('Recordings')
            await waitFor(() => expect(screen.queryByPlaceholderText('Loading projects…')).toBeNull())

            await pickProjects(kind, MOCK_DEFAULT_TEAM.name)
            await waitFor(() => expect(reads.at(-1)?.get('team_ids')).toBe(`[${TEAM_ID}]`))
            expect(await exportMenuItems()).toEqual(['Selected projects in this period (1)'])

            const before = reads.length
            await pickProjects(kind, 'Select all')
            // Every project is the whole organization, which is a read with no filter at all.
            await waitFor(() => expect(reads.length).toBeGreaterThan(before))
            expect(reads.at(-1)?.get('team_ids')).toBeNull()
            expect(await exportMenuItems()).toEqual(['All projects in this period'])
        }
    )

    it('a project breakdown asks for the top projects and shows the rest folded', async () => {
        useMocks(mocks('usage'))
        await renderPage('usage')
        await screen.findByText('Recordings')

        await userEvent.click(screen.getByText('Project'))

        await waitFor(() => expect(reads.at(-1)?.get('breakdowns')).toBe('["type","team"]'))
        expect(reads.at(-1)?.get('top_projects')).toBe('20')
        expect(screen.getByText('Show projects')).toBeInTheDocument()
        expect(screen.getByText('Top 20')).toBeInTheDocument()
        expect(await screen.findByText(`Events - ${MOCK_DEFAULT_TEAM.name}`)).toBeInTheDocument()
        expect(screen.getByText('All other projects')).toBeInTheDocument()

        expect(await exportMenuItems()).toEqual([
            'All projects in this period',
            "The chart's series (top 20 and the rest folded)",
        ])
    })

    it.each([
        {
            kind: 'usage' as Kind,
            answer: refusal('usage_query_timeout', 'Billing cancelled the read.'),
            shows: 'This took too long to load. Select fewer projects or products, choose a shorter date range, or export it instead.',
        },
        {
            kind: 'usage' as Kind,
            answer: refusal('usage_breakdown_too_large', 'Billing refused the breakdown.'),
            shows: /^This breakdown is too large to show at once\./,
        },
        {
            kind: 'usage' as Kind,
            answer: refusal(
                'usage_date_range_too_long',
                'The date range is longer than a year. Choose a range of at most a year.'
            ),
            shows: 'The date range is longer than a year. Choose a range of at most a year.',
        },
        {
            kind: 'usage' as Kind,
            answer: timeseries([]),
            shows: "We couldn't find any usage data for your current query.",
        },
        {
            kind: 'spend' as Kind,
            answer: refusal('usage_breakdown_too_large', 'Billing refused the breakdown.'),
            shows: /^This breakdown is too large to show at once\./,
        },
        {
            kind: 'spend' as Kind,
            answer: timeseries([]),
            shows: "We couldn't find any spend data for your current query.",
        },
    ])(
        'the $kind page says what to do for $shows, with no table and no error toast',
        async ({ kind, answer, shows }) => {
            useMocks(mocks(kind, () => answer))
            await renderPage(kind)

            expect(await screen.findByText(shows)).toBeInTheDocument()
            expect(screen.queryByRole('table')).toBeNull()
            expect(screen.queryByTestId('error-toast')).toBeNull()
        }
    )
})
