import type { Meta, StoryObj } from '@storybook/react'

import { BroadcastPayload, NAV_PANEL_PLACEMENT } from './navPanelAdShared'
import { NavPanelBroadcastAd } from './NavPanelBroadcastAd'

const meta = {
    title: 'Components/NavPanelBroadcastAd',
    parameters: { layout: 'padded', testOptions: { snapshotBrowsers: [] } },
} satisfies Meta

export default meta
type Story = StoryObj<{}>

// The card's width in the sidebar at its default width (215px).
const broadcastStory = (broadcast: BroadcastPayload): Story => ({
    render: (): JSX.Element => (
        <div className="w-[199px]">
            <NavPanelBroadcastAd broadcast={broadcast} placement={NAV_PANEL_PLACEMENT.SIDEBAR} />
        </div>
    ),
})

export const ProductWithCtas: Story = broadcastStory({
    broadcast: 'storybook-broadcast-product',
    title: 'MCP analytics is out of beta',
    text: 'See which tools agents call on your MCP server, and where they fail.',
    productKey: 'mcp_analytics',
    ctas: [
        { text: 'Open MCP analytics', href: '/mcp-analytics/dashboard' },
        { text: 'Docs', href: 'https://posthog.com/docs/mcp-analytics' },
    ],
})

export const Html: Story = broadcastStory({
    broadcast: 'storybook-broadcast-html',
    title: 'Three new things this week',
    html: '<ul><li><strong>Funnels</strong> by group</li><li>Faster replays</li><li>Dark mode <em>everywhere</em></li></ul><p>More in the <a href="https://posthog.com/changelog" target="_blank">changelog</a>.</p>',
    ctas: [{ text: 'See what is new', href: '/project/1' }],
})
