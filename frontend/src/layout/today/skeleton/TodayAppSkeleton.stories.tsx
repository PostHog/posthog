import { Meta, StoryObj } from '@storybook/react'

import { TodayAppSkeleton } from './TodayAppSkeleton'

const meta: Meta<typeof TodayAppSkeleton> = {
    title: 'Layout/Today/App skeleton',
    component: TodayAppSkeleton,
    parameters: {
        layout: 'fullscreen',
        testOptions: { snapshotBrowsers: [] },
    },
}
export default meta

type Story = StoryObj<typeof TodayAppSkeleton>

export const WithSidebar: Story = {
    args: { layout: { railTiles: 5, footTile: true, sidebarWidth: 312 } },
}

export const WithoutSidebar: Story = {
    args: { layout: { railTiles: 3, footTile: true, sidebarWidth: 0 } },
}
