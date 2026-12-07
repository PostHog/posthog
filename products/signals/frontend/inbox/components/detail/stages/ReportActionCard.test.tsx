import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import posthog from 'posthog-js'

import { initKeaTests } from '~/test/init'

import { makeReport } from '../../../__mocks__/inboxMocks'
import { primaryReportPullRequest } from '../../../utils/reportPullRequests'
import { ReportActionCard } from './ReportActionCard'

const title = 'Preserve the cart when checkout fails'
const pullRequestUrl = 'https://github.com/example/shop/pull/42'

describe('ReportActionCard', () => {
    beforeEach(() => initKeaTests(false))
    afterEach(() => {
        cleanup()
        jest.restoreAllMocks()
    })

    it.each([
        ['a click', (link: HTMLElement) => fireEvent.click(link)],
        ['a modifier click', (link: HTMLElement) => fireEvent.click(link, { ctrlKey: true })],
        [
            'a middle click',
            (link: HTMLElement) => fireEvent(link, new MouseEvent('auxclick', { bubbles: true, button: 1 })),
        ],
    ])('tracks %s separately for the title and button links', (_activation, activate) => {
        const report = makeReport({ title, implementation_pr_url: ' http://www.github.com/example/shop/pull/42\n' })
        const capture = jest.spyOn(posthog, 'capture')
        render(
            <ReportActionCard report={report} selectedPullRequest={primaryReportPullRequest(report)} artefacts={[]} />
        )

        const titleLink = screen.getByText(title, { selector: 'a' })
        const buttonLink = screen.getByTestId('inbox-report-action-open-pr')
        const properties = { action_type: 'open_pr', surface: 'detail_pane', report_id: report.id }

        expect(titleLink).toHaveAttribute('href', pullRequestUrl)
        expect(titleLink).toHaveAttribute('target', '_blank')
        expect(buttonLink).toHaveAttribute('href', pullRequestUrl)
        expect(titleLink).toHaveClass('ph-no-capture')
        expect(buttonLink).toHaveClass('ph-no-capture')
        expect(fireEvent.dragStart(titleLink)).toBe(false)
        activate(titleLink)
        activate(buttonLink)
        expect(capture).toHaveBeenNthCalledWith(
            1,
            'Inbox report action',
            expect.objectContaining({ ...properties, trigger: 'card' }),
            undefined
        )
        expect(capture).toHaveBeenNthCalledWith(
            2,
            'Inbox report action',
            expect.objectContaining({ ...properties, trigger: 'button' }),
            undefined
        )
    })

    it('expands commits independently of the pull request link', () => {
        const report = makeReport({ title, implementation_pr_url: pullRequestUrl })
        const capture = jest.spyOn(posthog, 'capture')
        const commit = {
            id: 'commit-1',
            type: 'commit',
            task_id: `${report.id}-task-impl`,
            created_at: '2026-06-11T10:00:00Z',
            content: { repository: 'example/shop', commit_sha: 'abc1234', message: `fix(checkout): ${title}` },
        }
        render(
            <ReportActionCard
                report={report}
                selectedPullRequest={primaryReportPullRequest(report)}
                artefacts={[commit]}
            />
        )

        fireEvent.click(screen.getByTestId('inbox-report-action-details'))

        expect(screen.getByText('abc1234')).toBeVisible()
        expect(screen.getByText('Hide details')).toHaveAttribute('aria-expanded', 'true')
        expect(capture).not.toHaveBeenCalled()
    })

    it.each([' https://github.com/example/shop/pull/43', 'https://github.com/example//shop/pull/43'])(
        'hides commit details when a sibling attachment may be for the same repository (%s)',
        (siblingUrl) => {
            const report = makeReport({ title, implementation_pr_url: pullRequestUrl })
            const [selectedPullRequest] = report.pull_requests ?? []
            report.pull_requests = [selectedPullRequest, { ...selectedPullRequest, id: 'sibling', url: siblingUrl }]
            const commit = {
                id: 'commit-1',
                type: 'commit',
                task_id: `${report.id}-task-impl`,
                created_at: '2026-06-11T10:00:00Z',
                content: {
                    repository: 'example/shop',
                    commit_sha: 'abc1234',
                    message: 'fix(checkout): Update receipt',
                },
            }
            render(<ReportActionCard report={report} selectedPullRequest={selectedPullRequest} artefacts={[commit]} />)

            expect(screen.getByText(title, { selector: 'a' })).toHaveAttribute('href', pullRequestUrl)
            expect(screen.queryByTestId('inbox-report-action-details')).not.toBeInTheDocument()
        }
    )

    it.each([
        ['no pull request is attached', null],
        ['the stored URL is not a pull request', 'https://github.com/example/shop/issues/42'],
        ['the stored URL is on another host', 'https://example.com/shop/checkout/pull/42'],
        [
            'the browser resolves the URL to a different pull request',
            'https://github.com/example/shop/pull/42/files/../../43',
        ],
    ])('shows a plain title when %s', (_condition, url) => {
        const report = makeReport({ title, implementation_pr_url: url })
        render(
            <ReportActionCard report={report} selectedPullRequest={primaryReportPullRequest(report)} artefacts={[]} />
        )

        expect(screen.getByText(title)).toBeVisible()
        expect(screen.queryByRole('link')).not.toBeInTheDocument()
    })
})
