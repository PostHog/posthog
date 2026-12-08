import type { Meta, StoryObj } from '@storybook/react'

import { CustomerLinkedPullRequests } from './CustomerLinkedPullRequests'

const meta: Meta<typeof CustomerLinkedPullRequests> = {
    title: 'Scenes-App/Support/CustomerLinkedPullRequests',
    component: CustomerLinkedPullRequests,
    decorators: [
        (Story) => (
            <div className="w-[380px] p-4 bg-surface-primary">
                <Story />
            </div>
        ),
    ],
    parameters: {
        layout: 'padded',
        viewMode: 'story',
        // The list is used in the customer ticket view only, so this renders as a smoke test without baselines.
        testOptions: { snapshotBrowsers: [] },
    },
}
export default meta

type Story = StoryObj<typeof CustomerLinkedPullRequests>

export const SharedPullRequests: Story = {
    args: {
        pullRequests: [
            { title: 'Bind the checkout click handler after hydration', status: 'Merged', status_category: 'done' },
            {
                title: 'Retry the payment webhook after a timeout, with a title that is too long to fit',
                status: 'Changes requested',
                status_category: 'in_progress',
            },
            { title: 'Add a Safari regression test for checkout', status: null, status_category: null },
        ],
    },
}
