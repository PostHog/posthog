import type { Meta, StoryObj } from '@storybook/react'

import { makeTraceListItem, makeTracePersonItem, makeTracePreview, ready } from '../../traces/testFixtures'
import { ToReviewSection } from './ToReviewSection'

const ITEMS = [
    makeTraceListItem({
        id: 't1',
        name: 'answer-billing-question',
        createdAt: '2026-11-19T10:42:00Z',
        hasError: true,
        totals: { ...makeTraceListItem().totals, latencyMs: 3120, costUsd: 0.0184 },
    }),
    makeTraceListItem({
        id: 't2',
        name: 'plan-weekend-trip',
        createdAt: '2026-11-19T10:05:00Z',
        isSlow: true,
        totals: { ...makeTraceListItem().totals, latencyMs: 24800, costUsd: 0.21 },
    }),
    makeTraceListItem({
        id: 't3',
        name: 'summarize-support-ticket',
        createdAt: '2026-11-19T09:31:00Z',
        hasError: true,
        isSlow: true,
        totals: { ...makeTraceListItem().totals, latencyMs: 61200, costUsd: 1.37 },
    }),
    makeTraceListItem({ id: 't4', name: null, createdAt: '2026-11-19T08:12:00Z', hasError: true }),
]

const PREVIEWS = new Map([
    ['t1', ready(makeTracePreview('t1'))],
    [
        't2',
        ready(
            makeTracePreview('t2', {
                input: 'Plan a three day trip to Lisbon with a budget of 600 euros, staying near the old town, with one day trip out of the city and a list of places to eat that are open late on a Sunday.',
            })
        ),
    ],
    ['t3', ready(makeTracePreview('t3', { input: null, inputMissingReason: 'too_large' }))],
    ['t4', ready(makeTracePreview('t4', { input: null }))],
])

const PEOPLE = new Map([
    ['t1', ready(makeTracePersonItem('t1').person)],
    ['t2', ready({ distinctId: 'sam@example.com', label: 'Sam Example' })],
    ['t3', ready(null)],
    ['t4', { status: 'error' as const }],
])

const meta: Meta<typeof ToReviewSection> = {
    title: 'Scenes-App/AI observability/Home/To review section',
    component: ToReviewSection,
    parameters: { testOptions: { snapshotBrowsers: [] }, mockDate: '2026-11-19' },
    args: {
        items: ITEMS,
        loading: false,
        failure: null,
        previews: PREVIEWS,
        people: PEOPLE,
        onRetry: () => {},
        traceHref: (item) => `/ai-observability/traces?view=needs_review&trace=${item.id}`,
        viewAllHref: '/ai-observability/traces?view=needs_review',
    },
    decorators: [
        (StoryComponent) => (
            <div className="max-w-3xl">
                <StoryComponent />
            </div>
        ),
    ],
}
export default meta

type Story = StoryObj<typeof ToReviewSection>

export const Ready: Story = {}

export const CellsLoading: Story = { args: { previews: new Map(), people: new Map() } }

export const Loading: Story = { args: { items: null } }

export const Empty: Story = { args: { items: [] } }

export const Failed: Story = { args: { items: null, failure: 'error' } }

export const Forbidden: Story = { args: { items: null, failure: 'forbidden' } }

export const Narrow: Story = {
    decorators: [
        (StoryComponent) => (
            <div className="w-80">
                <StoryComponent />
            </div>
        ),
    ],
}
