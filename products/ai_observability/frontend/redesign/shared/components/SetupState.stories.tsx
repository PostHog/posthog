import type { Meta, StoryObj } from '@storybook/react'

import { SetupState } from './SetupState'

const EXAMPLE_ROWS = ['Refund requests', 'Account login help', 'Order tracking', 'Product comparisons']

const meta: Meta<typeof SetupState> = {
    title: 'Scenes-App/AI observability/Shared/Setup state',
    component: SetupState,
    args: {
        title: 'See what people ask your AI about',
        description: 'Clusters group your traces by topic once a day, so you can see the most common requests.',
        primaryAction: { label: 'Set up clusters', to: '/ai-observability/clusters', 'data-attr': 'story-set-up' },
        secondaryAction: {
            label: 'Learn more',
            to: 'https://posthog.com/docs/ai-observability/clusters',
            targetBlank: true,
            'data-attr': 'story-learn-more',
        },
        example: (
            <div className="flex flex-col gap-3 p-1">
                {EXAMPLE_ROWS.map((row) => (
                    <div key={row} className="flex justify-between">
                        <span>{row}</span>
                        <span>12%</span>
                    </div>
                ))}
            </div>
        ),
    },
}
export default meta

type Story = StoryObj<typeof SetupState>

export const Default: Story = {}
export const WithoutPrimary: Story = { args: { primaryAction: undefined } }
export const Narrow: Story = {
    decorators: [
        (Story) => (
            <div style={{ width: 320 }}>
                <Story />
            </div>
        ),
    ],
}
