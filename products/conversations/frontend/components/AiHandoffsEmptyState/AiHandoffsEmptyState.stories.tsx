import type { Meta, StoryObj } from '@storybook/react'

import { AiHandoffsEmptyState } from './AiHandoffsEmptyState'

const meta: Meta<typeof AiHandoffsEmptyState> = {
    title: 'Products/Support/AI handoffs/Empty state',
    component: AiHandoffsEmptyState,
    args: { inProgress: 0, hasActiveFilters: false, onClearFilters: () => {} },
    parameters: { testOptions: { snapshotBrowsers: [] } },
}
export default meta

type Story = StoryObj<typeof AiHandoffsEmptyState>

export const NothingWaiting: Story = {}

export const AgentWorking: Story = { args: { inProgress: 3 } }

export const NoFilterMatches: Story = { args: { hasActiveFilters: true } }
