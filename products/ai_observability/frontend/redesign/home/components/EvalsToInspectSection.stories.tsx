import type { Meta, StoryObj } from '@storybook/react'

import { EVALS_PAGE_PIECES } from '../EvalsToInspectHost'
import { EVALS_OVERVIEW } from '../homeFixtures'
import { EvalsToInspectSection } from './EvalsToInspectSection'

const TO_INSPECT = [...EVALS_OVERVIEW.evaluations].sort((a, b) => a.urgencyRank - b.urgencyRank).slice(0, 5)

const meta: Meta<typeof EvalsToInspectSection> = {
    title: 'Scenes-App/AI observability/Home/Evals to inspect section',
    component: EvalsToInspectSection,
    parameters: { testOptions: { snapshotBrowsers: [] }, mockDate: '2026-11-19' },
    args: {
        evaluations: TO_INSPECT,
        buckets: EVALS_OVERVIEW.buckets,
        loading: false,
        state: 'ok',
        onRetry: () => {},
        viewAllHref: '/ai-evals/evaluations?date_from=2026-11-12&date_to=2026-11-18',
        createHref: '/ai-evals/evaluations/templates',
        docsUrl: 'https://posthog.com/docs/ai-evals/evaluations',
        rowHref: (id) => `/ai-evals/evaluations/${id}`,
        ...EVALS_PAGE_PIECES,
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

type Story = StoryObj<typeof EvalsToInspectSection>

export const Ready: Story = {}

export const Loading: Story = { args: { evaluations: null, loading: true } }

export const NoEvals: Story = { args: { evaluations: [], state: 'no_evals' } }

export const NoResults: Story = { args: { state: 'no_results' } }

export const RangeTooLong: Story = { args: { evaluations: null, state: 'range_too_long' } }

export const Failed: Story = { args: { evaluations: null, state: 'failed' } }

export const Forbidden: Story = { args: { evaluations: null, state: 'forbidden' } }

export const Narrow: Story = {
    decorators: [
        (StoryComponent) => (
            <div className="w-80">
                <StoryComponent />
            </div>
        ),
    ],
}
