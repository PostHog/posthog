import { Meta, StoryObj } from '@storybook/react'

import { mswDecorator } from '~/mocks/browser'

import type { ProjectLimitsApi } from './generated/api.schemas'
import { TrainingBudgetCard } from './TrainingBudgetCard'

const LIMITS: ProjectLimitsApi = {
    max_training_runs_per_day: 3,
    training_runs_used: 1,
    next_slot_at: null,
    max_iterations_per_run: 10,
    max_live_pipelines: 3,
    live_pipelines: 2,
    max_training_spend_usd_per_month: 100,
    training_spend_ceiling_usd_per_month: 100,
    training_spend_usd: 18.4,
    training_spend_resets_at: '2026-04-01T00:00:00Z',
    max_training_runs_per_day_source: 'code',
    max_iterations_per_run_source: 'code',
    max_live_pipelines_source: 'code',
    max_training_spend_usd_per_month_source: 'code',
}

function withLimits(limits: ProjectLimitsApi): Meta['decorators'] {
    return [mswDecorator({ get: { '/api/projects/:team_id/autoresearch/limits/': limits } })]
}

const meta: Meta<typeof TrainingBudgetCard> = {
    component: TrainingBudgetCard,
    title: 'Products/Autoresearch/Training budget card',
    parameters: {
        mockDate: '2026-03-01T12:00:00Z',
        testOptions: { snapshotBrowsers: [], waitForSelector: '[data-attr="autoresearch-training-budget"]' },
    },
}
export default meta
type Story = StoryObj<typeof meta>

export const UnderBudget: Story = { decorators: withLimits(LIMITS) }

export const ProjectBudgetUsed: Story = {
    decorators: withLimits({
        ...LIMITS,
        max_training_spend_usd_per_month: 40,
        max_training_spend_usd_per_month_source: 'project_setting',
        training_spend_usd: 41.2,
    }),
}
