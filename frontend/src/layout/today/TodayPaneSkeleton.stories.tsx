import './TodayShell.scss'

import { Meta, StoryObj } from '@storybook/react'

import { TodayPaneSkeleton } from './TodayPaneSkeleton'

const meta: Meta<typeof TodayPaneSkeleton> = {
    title: 'Layout/Today/Pane skeleton',
    component: TodayPaneSkeleton,
    decorators: [
        (Story) => (
            <div className="w-64">
                <Story />
            </div>
        ),
    ],
    parameters: {
        testOptions: { snapshotBrowsers: [] },
    },
}
export default meta

export const Default: StoryObj<typeof TodayPaneSkeleton> = {}
