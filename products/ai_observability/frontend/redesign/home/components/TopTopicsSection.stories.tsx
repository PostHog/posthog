import type { Meta, StoryObj } from '@storybook/react'

import {
    LATEST_CLUSTER_RUN,
    LATEST_CLUSTER_RUN_NO_TOPICS,
    LATEST_CLUSTER_RUN_NONE,
    LATEST_CLUSTER_RUN_NOT_SET_UP,
} from '../homeFixtures'
import { TopTopicsSection } from './TopTopicsSection'

const meta: Meta<typeof TopTopicsSection> = {
    title: 'Scenes-App/AI observability/Home/Top topics section',
    component: TopTopicsSection,
    parameters: { testOptions: { snapshotBrowsers: [] } },
    args: {
        latest: LATEST_CLUSTER_RUN,
        loading: false,
        failure: null,
        onRetry: () => {},
        clusterHref: (id) => `/ai-observability/clusters/run-2026-11-30/${id}`,
        viewAllHref: '/ai-observability/clusters/run-2026-11-30',
        setupHref: '/ai-observability/clusters',
        docsUrl: 'https://posthog.com/docs/ai-observability/clusters',
    },
    decorators: [
        (StoryComponent) => (
            <div className="max-w-xl">
                <StoryComponent />
            </div>
        ),
    ],
}
export default meta

type Story = StoryObj<typeof TopTopicsSection>

export const Ready: Story = {}

export const Loading: Story = { args: { latest: null, loading: true } }

export const NotSetUp: Story = { args: { latest: LATEST_CLUSTER_RUN_NOT_SET_UP } }

export const NoRun: Story = { args: { latest: LATEST_CLUSTER_RUN_NONE } }

export const NoTopics: Story = { args: { latest: LATEST_CLUSTER_RUN_NO_TOPICS } }

export const Failed: Story = { args: { latest: null, failure: 'error' } }

export const Forbidden: Story = { args: { latest: null, failure: 'forbidden' } }

export const Narrow: Story = {
    decorators: [
        (StoryComponent) => (
            <div className="w-72">
                <StoryComponent />
            </div>
        ),
    ],
}
