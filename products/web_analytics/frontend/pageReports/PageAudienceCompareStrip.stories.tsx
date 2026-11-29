import type { Meta, StoryObj } from '@storybook/react'

import { PagePerformanceCard } from 'scenes/web-analytics/PagePerformanceCard'

import { AgentNotFoundPathsTable } from './AgentNotFoundPathsTable'
import { AgentNotFoundPath, PageAudienceCompare } from './pageAudienceCompare'
import { PageAudienceCompareStrip } from './PageAudienceCompareStrip'

const COMPARE: PageAudienceCompare = {
    humanVisitors: { current: 1240, previous: 1105 },
    humanViews: { current: 1630, previous: 1490 },
    agentClients: { current: 3120, previous: 2380 },
    agentRequests: { current: 14200, previous: 9900 },
    agentFamilies: 12,
    agentNames: ['ChatGPT', 'Claude', 'DuckDuckGo AI', 'Perplexity User', 'OpenAI Search'],
    agentMarkdownRequests: 870,
    agentNotFound: 46,
}

const NOT_FOUND_PATHS: AgentNotFoundPath[] = [
    {
        path: '/docs/getting-started/null',
        agentRequests: 31,
        agentFamilies: 1,
        agentNames: ['ChatGPT'],
        humanRequests: 0,
        lastSeen: '2026-08-12T09:30:00Z',
    },
    {
        path: '/docs/getting-started/reference.md',
        agentRequests: 11,
        agentFamilies: 3,
        agentNames: ['ChatGPT', 'Claude', 'Perplexity User'],
        humanRequests: 2,
        lastSeen: '2026-08-11T17:05:00Z',
    },
    {
        path: '/docs/getting-started/setup.md',
        agentRequests: 4,
        agentFamilies: 2,
        agentNames: ['Claude', 'DuckDuckGo AI'],
        humanRequests: 0,
        lastSeen: '2026-08-09T08:45:00Z',
    },
]

interface AgentsVsHumansProps {
    compare: PageAudienceCompare | null
    notFoundPaths: AgentNotFoundPath[] | null
    serverLogsMeasured: boolean
}

function AgentsVsHumans({ compare, notFoundPaths, serverLogsMeasured }: AgentsVsHumansProps): JSX.Element {
    return (
        <div className="@container/main-content flex flex-col gap-4 p-4">
            <PageAudienceCompareStrip
                compare={compare}
                compareLoading={false}
                bounceRate={0.43}
                bounceRateLoading={false}
                serverLogsMeasured={serverLogsMeasured}
            />
            {serverLogsMeasured ? (
                <PagePerformanceCard title="Where agents get stuck">
                    <AgentNotFoundPathsTable
                        rows={notFoundPaths}
                        loading={false}
                        host="docs.example.com"
                        onPathClick={() => {}}
                    />
                </PagePerformanceCard>
            ) : null}
        </div>
    )
}

const meta: Meta<typeof AgentsVsHumans> = {
    title: 'Scenes-App/Web Analytics/Page reports/Agents vs humans',
    component: AgentsVsHumans,
    parameters: {
        layout: 'fullscreen',
        mockDate: '2026-08-13 12:00:00',
        testOptions: { waitForLoadersToDisappear: false, snapshotBrowsers: [] },
    },
}
export default meta

type Story = StoryObj<typeof AgentsVsHumans>

export const AgentTraffic: Story = {
    args: { compare: COMPARE, notFoundPaths: NOT_FOUND_PATHS, serverLogsMeasured: true },
}

export const NoAgentErrors: Story = {
    args: {
        compare: {
            ...COMPARE,
            agentClients: { current: 140, previous: 0 },
            agentRequests: { current: 380, previous: 0 },
            agentFamilies: 3,
            agentNames: ['ChatGPT', 'Claude', 'Perplexity User'],
            agentMarkdownRequests: 40,
            agentNotFound: 0,
        },
        notFoundPaths: [],
        serverLogsMeasured: true,
    },
}

export const NoServerLogs: Story = {
    args: {
        compare: {
            ...COMPARE,
            agentClients: { current: 0, previous: 0 },
            agentRequests: { current: 0, previous: 0 },
            agentFamilies: 0,
            agentNames: [],
            agentMarkdownRequests: 0,
            agentNotFound: 0,
        },
        notFoundPaths: null,
        serverLogsMeasured: false,
    },
}
