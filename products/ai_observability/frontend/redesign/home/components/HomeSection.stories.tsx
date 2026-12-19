import type { Meta, StoryObj } from '@storybook/react'

import { HomeSection } from './HomeSection'
import { HomeSectionMessage } from './HomeSectionMessage'
import { HomeSectionRetry } from './HomeSectionRetry'
import { HomeSectionSkeleton } from './HomeSectionSkeleton'

const meta: Meta<typeof HomeSection> = {
    title: 'Scenes-App/AI observability/Home/Home section',
    component: HomeSection,
    parameters: { testOptions: { snapshotBrowsers: [] } },
    args: {
        title: 'Top topics',
        viewAllHref: '/ai-observability/clusters',
        viewAllDataAttr: 'home-section-story-view-all',
        'data-attr': 'home-section-story',
        children: (
            <div className="flex flex-col gap-1">
                {['Refund requests', 'Password resets', 'Shipping delays'].map((topic) => (
                    <div key={topic} className="truncate p-1">
                        {topic}
                    </div>
                ))}
            </div>
        ),
    },
    decorators: [
        (StoryComponent) => (
            <div className="max-w-md">
                <StoryComponent />
            </div>
        ),
    ],
}
export default meta

type Story = StoryObj<typeof HomeSection>

export const Rows: Story = {}

export const HeaderContentNarrow: Story = {
    args: {
        headerContent: (
            <span className="min-w-0 truncate text-xs text-secondary">Latest run · Nov 30, 2026 · last 7 days</span>
        ),
    },
    decorators: [
        (StoryComponent) => (
            <div className="w-80">
                <StoryComponent />
            </div>
        ),
    ],
}

export const Message: Story = {
    args: {
        children: <HomeSectionMessage text="No cluster run yet" />,
    },
}

export const Retry: Story = {
    args: {
        children: (
            <HomeSectionRetry
                text="Could not load the topics"
                onRetry={() => {}}
                data-attr="home-section-story-retry"
            />
        ),
    },
}

export const Skeleton: Story = {
    args: { children: <HomeSectionSkeleton rows={4} rowHeight="h-8" /> },
}
