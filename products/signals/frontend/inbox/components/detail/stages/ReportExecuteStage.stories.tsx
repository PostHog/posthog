import type { Meta, StoryObj } from '@storybook/react'

import { QuillSurfaceContext } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { makeReport } from '../../../__mocks__/inboxMocks'
import { primaryReportPullRequest } from '../../../utils/reportPullRequests'
import { ReportExecuteStage } from './ReportExecuteStage'

const meta: Meta<typeof ReportExecuteStage> = {
    title: 'Scenes-App/Inbox/ReportExecuteStage',
    component: ReportExecuteStage,
    decorators: [
        (Story) => (
            <div className="w-full max-w-xl" data-quill>
                <QuillSurfaceContext.Provider value>
                    <Story />
                </QuillSurfaceContext.Provider>
            </div>
        ),
    ],
}
export default meta

type Story = StoryObj<typeof ReportExecuteStage>

const reportFields = {
    id: 'checkout-report',
    title: 'Preserve the cart when checkout fails',
    summary: '## Solution\n\nKeep cart items available so shoppers can retry a failed payment.',
    repo_slug: 'example/shop',
}
const report = makeReport(reportFields)
const reportWithPullRequest = makeReport({
    ...reportFields,
    implementation_pr_url: 'https://github.com/example/shop/pull/42',
    implementation_pr_state: 'open',
})

export const RecommendedAction: Story = {
    args: { report, selectedPullRequest: primaryReportPullRequest(report), artefacts: [] },
}

export const AttachedPullRequest: Story = {
    args: {
        report: reportWithPullRequest,
        selectedPullRequest: primaryReportPullRequest(reportWithPullRequest),
        artefacts: [
            {
                id: 'cart-commit',
                type: 'commit',
                task_id: 'checkout-report-task-impl',
                created_at: '2026-06-11T10:00:00Z',
                content: {
                    branch: 'fix/checkout-retry',
                    commit_sha: 'abc1234',
                    message: 'fix(checkout): preserve the cart when checkout fails',
                    repository: 'example/shop',
                },
            },
        ],
    },
}
