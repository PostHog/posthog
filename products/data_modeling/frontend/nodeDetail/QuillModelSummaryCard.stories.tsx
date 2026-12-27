import type { Meta, StoryObj } from '@storybook/react'

import { QuillModelMetadata } from './QuillModelMetadata'
import { QuillModelSummaryCard } from './QuillModelSummaryCard'

const meta: Meta<typeof QuillModelSummaryCard> = {
    title: 'Products/Data modeling/Model summary card',
    component: QuillModelSummaryCard,
    decorators: [
        (Story) => (
            // The card is width-filling by design, so a story needs a definite column to sit in:
            // Storybook's padded root is shrink-to-fit and collapses it to nothing otherwise.
            <div className="w-[56rem]">
                <Story />
            </div>
        ),
    ],
    args: {
        dataAttr: 'model-summary-card-story',
        children: <span className="font-semibold">Runs on demand</span>,
        metadata: <QuillModelMetadata createdAt="2026-01-10T10:00:00Z" loading={false} />,
    },
    parameters: { mockDate: '2026-09-14', testOptions: { snapshotBrowsers: ['chromium'] } },
}
export default meta

type Story = StoryObj<typeof QuillModelSummaryCard>
export const Default: Story = {}
export const Narrow: Story = {
    decorators: [
        (Story) => (
            <div className="w-128 max-w-full">
                <Story />
            </div>
        ),
    ],
}
