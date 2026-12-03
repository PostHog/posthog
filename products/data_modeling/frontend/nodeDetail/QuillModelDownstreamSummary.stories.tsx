import type { Meta, StoryObj } from '@storybook/react'

import { QuillModelDownstreamSummary } from './QuillModelDownstreamSummary'

const meta: Meta<typeof QuillModelDownstreamSummary> = {
    title: 'Products/Data modeling/Model downstream summary',
    component: QuillModelDownstreamSummary,
    decorators: [
        (Story) => (
            <dl className="text-sm">
                <Story />
            </dl>
        ),
    ],
    args: { downstreamCount: 3, lineageUrl: '#lineage' },
    parameters: { testOptions: { snapshotBrowsers: ['chromium'] } },
}
export default meta

type Story = StoryObj<typeof QuillModelDownstreamSummary>
export const Default: Story = {}
export const OneDependentModel: Story = { args: { downstreamCount: 1 } }
export const NoDependentModels: Story = { args: { downstreamCount: 0 } }
export const Loading: Story = {
    parameters: { testOptions: { waitForLoadersToDisappear: false } },
    args: { loading: true },
}
