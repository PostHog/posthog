import type { Meta, StoryObj } from '@storybook/react'

import { fn } from 'storybook/test'

import { AlertDestinationList } from './AlertDestinationList'
import { QuillAlertDestinationList } from './QuillAlertDestinationList'

const meta: Meta<typeof AlertDestinationList> = {
    title: 'Components/Alert destinations/List',
    component: AlertDestinationList,
    parameters: { layout: 'padded', testOptions: { snapshotBrowsers: [] } },
    args: {
        loading: false,
        existing: [{ key: 'saved', title: 'Slack', detail: '#alerts', tags: [{ label: 'Paused' }], onDelete: fn() }],
        pending: [{ key: 'pending', title: 'Webhook', detail: 'https://example.com', onRemove: fn() }],
    },
}
export default meta
type Story = StoryObj<typeof AlertDestinationList>

export const Lemon: Story = {}
export const Quill: Story = { render: (args) => <QuillAlertDestinationList {...args} /> }
