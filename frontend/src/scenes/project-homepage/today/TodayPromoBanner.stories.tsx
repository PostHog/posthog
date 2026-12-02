import type { Meta, StoryObj } from '@storybook/react'

import { mswDecorator } from '~/mocks/browser'

import { TodayBroadcastBanner } from './TodayBroadcastBanner'
import { TodayMcpBanner } from './TodayMcpBanner'

const meta = {
    title: 'Scenes-App/Today/Promo banner',
    parameters: {
        layout: 'padded',
        testOptions: { snapshotBrowsers: [] },
    },
    decorators: [
        (Story) => (
            <div data-quill className="max-w-[720px]">
                <Story />
            </div>
        ),
    ],
} satisfies Meta

export default meta
type Story = StoryObj<{}>

export const Broadcast: Story = {
    render: () => (
        <TodayBroadcastBanner
            broadcast={{
                broadcast: 'storybook-broadcast',
                title: 'MCP analytics is out of beta',
                text: 'See which tools agents call on your MCP server, and where they fail.',
                productKey: 'mcp_analytics',
                ctas: [
                    { text: 'Open MCP analytics', href: '/mcp-analytics/dashboard' },
                    { text: 'Docs', href: 'https://posthog.com/docs/mcp-analytics' },
                ],
            }}
        />
    ),
}

export const BroadcastHtml: Story = {
    render: () => (
        <TodayBroadcastBanner
            broadcast={{
                broadcast: 'storybook-broadcast-html',
                title: 'Three new things this week',
                html: '<ul><li><strong>Funnels</strong> by group</li><li>Faster replays</li><li>Dark mode <em>everywhere</em></li></ul><p>More in the <a href="https://posthog.com/changelog" target="_blank">changelog</a>.</p>',
            }}
        />
    ),
}

export const McpConnect: Story = {
    decorators: [mswDecorator({ get: { '/api/oauth/connected-apps/': [] } })],
    render: () => <TodayMcpBanner />,
    parameters: { testOptions: { waitForSelector: '[aria-label="Copy MCP install command"]' } },
}
