import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { Provider } from 'kea'
import { router } from 'kea-router'

import { urls } from 'scenes/urls'

import { initKeaTests } from '~/test/init'

import { accountsScoutReportsList } from 'products/customer_analytics/frontend/generated/api'
import type { AccountScoutReportApi } from 'products/customer_analytics/frontend/generated/api.schemas'

import { AccountScoutReports } from './AccountScoutReports'

jest.mock('products/customer_analytics/frontend/generated/api', () => ({
    ...jest.requireActual('products/customer_analytics/frontend/generated/api'),
    accountsScoutReportsList: jest.fn(),
}))

const listReports = jest.mocked(accountsScoutReportsList)
const report: AccountScoutReportApi = {
    id: 'report-one',
    title: 'Usage shifted',
    scout_name: 'signals-scout-customer-analytics',
    created_at: '2026-11-30T10:00:00Z',
}

function tile(accountId: string): JSX.Element {
    return (
        <Provider>
            <AccountScoutReports accountId={accountId} instanceId="reports" />
        </Provider>
    )
}

describe('AccountScoutReports', () => {
    beforeEach(() => {
        initKeaTests()
        listReports.mockReset()
    })

    afterEach(cleanup)

    it('links back to the same account view and appends the next page without duplicates', async () => {
        listReports.mockResolvedValueOnce({
            results: [report],
            next: 'http://localhost/?before=2026-11-30T10%3A00%3A00Z&before_id=report-one',
        })
        listReports.mockResolvedValueOnce({
            results: [report, { ...report, id: 'report-two', title: 'Engagement dropped' }],
            next: null,
        })
        const accountPath = urls.customerAnalyticsAccount('account-one', 'view:qa-view')
        router.actions.push(`/project/${MOCK_DEFAULT_TEAM.id}${accountPath}`, { range: '30d' })
        render(tile('account-one'))

        const link = await screen.findByText('Usage shifted')
        const reportUrl = new URL(link.getAttribute('href')!, 'http://localhost')
        expect(reportUrl.pathname).toBe(`/project/${MOCK_DEFAULT_TEAM.id}${urls.inboxReport('reports', report.id)}`)
        expect(reportUrl.searchParams.get('back')).toBe(`${accountPath}?range=30d`)
        fireEvent.click(screen.getByText('Load more'))
        expect(await screen.findByText('Engagement dropped')).toBeInTheDocument()
        expect(screen.getAllByRole('link').map((link) => link.textContent)).toEqual([
            'Usage shifted',
            'Engagement dropped',
        ])
        fireEvent.click(link)
        expect(router.values.searchParams.back).toBe(`${accountPath}?range=30d`)
    })

    it('refreshes the first page to show new reports without navigating away', async () => {
        const newReport = { ...report, id: 'report-new', title: 'New Scout report' }
        listReports
            .mockResolvedValueOnce({ results: [report], next: null })
            .mockResolvedValueOnce({ results: [newReport, report], next: null })
        render(tile('account-one'))

        expect(await screen.findByText(report.title!)).toBeInTheDocument()
        fireEvent.click(screen.getByLabelText('Refresh Scout reports'))

        expect(await screen.findByText(newReport.title)).toBeInTheDocument()
        expect(screen.getAllByRole('link').map((link) => link.textContent)).toEqual([newReport.title, report.title])
        expect(listReports).toHaveBeenLastCalledWith(String(MOCK_DEFAULT_TEAM.id), 'account-one', {
            before: undefined,
            before_id: undefined,
        })
    })

    it('can load older reports when the first page has no visible reports', async () => {
        listReports
            .mockResolvedValueOnce({ results: [], next: 'http://localhost/?before=2026-11-30&before_id=hidden' })
            .mockResolvedValueOnce({ results: [report], next: null })
        render(tile('account-one'))

        expect(
            await screen.findByText('No Scout reports found yet. Load more to check older reports.')
        ).toBeInTheDocument()
        fireEvent.click(screen.getByRole('button', { name: 'Load more' }))
        expect(await screen.findByText(report.title!)).toBeInTheDocument()
    })

    it('does not show a previous account response after navigation', async () => {
        type ReportPage = Awaited<ReturnType<typeof accountsScoutReportsList>>
        let resolvePrevious!: (page: ReportPage) => void
        const previous = new Promise<ReportPage>((resolve) => {
            resolvePrevious = resolve
        })
        listReports.mockReturnValueOnce(previous).mockResolvedValueOnce({ results: [], next: null })
        const { rerender } = render(tile('account-one'))
        rerender(tile('account-two'))

        expect(await screen.findByText('No Scout reports are linked to this account.')).toBeInTheDocument()
        await act(async () => resolvePrevious({ results: [report], next: null }))
        expect(screen.queryByText('Usage shifted')).not.toBeInTheDocument()
    })

    it('offers a retry when the request fails', async () => {
        listReports.mockRejectedValueOnce(new Error('Network error')).mockResolvedValueOnce({ results: [], next: null })
        render(tile('account-one'))

        expect(await screen.findByText('Could not load Scout reports.')).toBeInTheDocument()
        fireEvent.click(screen.getAllByText('Retry')[0])
        expect(await screen.findByText('No Scout reports are linked to this account.')).toBeInTheDocument()
    })
})
