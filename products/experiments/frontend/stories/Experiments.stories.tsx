import { Meta, StoryObj } from '@storybook/react'

import { App } from 'scenes/App'
import { urls } from 'scenes/urls'

import { mswDecorator } from '~/mocks/browser'
import EXPERIMENT_DRAFT from '~/mocks/fixtures/api/experiments/_experiment_draft.json'
import EXPERIMENT_WITH_LEGACY_FUNNELS_QUERY from '~/mocks/fixtures/api/experiments/experiment_with_funnels_query.json'
import EXPERIMENT_WITH_MULTIPLE_METRICS from '~/mocks/fixtures/api/experiments/experiment_with_multiple_metrics.json'
import EXPERIMENT_WITH_LEGACY_TRENDS_QUERY from '~/mocks/fixtures/api/experiments/experiment_with_trends_query.json'
import { toPaginatedResponse } from '~/mocks/handlers'

const meta: Meta = {
    component: App,
    title: 'Scenes-App/Experiments',
    parameters: {
        layout: 'fullscreen',
        viewMode: 'story',
        mockDate: '2025-01-27',
        pageUrl: urls.experiments(),
        testOptions: { viewport: { width: 1300, height: 2000 } },
    },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/experiments/': toPaginatedResponse([
                    EXPERIMENT_DRAFT,
                    // Short tags are the case where the Tags column used to collapse to one tag per line
                    { ...EXPERIMENT_WITH_LEGACY_TRENDS_QUERY, tags: ['b2b', 'ios', 'q4', 'web'] },
                    { ...EXPERIMENT_WITH_LEGACY_FUNNELS_QUERY, tags: ['au', 'br', 'ca', 'fr', 'it', 'jp'] },
                    EXPERIMENT_WITH_MULTIPLE_METRICS,
                ]),
                '/api/projects/:team_id/experiment_holdouts': [],
                '/api/projects/:team_id/experiment_saved_metrics/': [],
            },
        }),
    ],
}
export default meta
type Story = StoryObj<{}>

export const Experiments: Story = {}
