import type { Meta, StoryObj } from '@storybook/react'

import { mswDecorator } from '~/mocks/browser'

import { REFRESH_INTERVAL_OPTIONS } from '../../scenes/sources/businessKnowledgeLogic'
import { NotionSourceForm } from './NotionSourceForm'

const meta: Meta<typeof NotionSourceForm> = {
    title: 'Scenes-App/BusinessKnowledge/NotionSourceForm',
    component: NotionSourceForm,
    parameters: {
        layout: 'padded',
        viewMode: 'story',
        // Used by one modal tab, so the story checks that it renders and adds no visual baseline.
        testOptions: {
            snapshotBrowsers: [],
            waitForSelector: '[data-attr=business-knowledge-notion-token]',
        },
    },
    args: { refreshIntervalOptions: REFRESH_INTERVAL_OPTIONS },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/business_knowledge/sources/': { count: 0, results: [] },
                '/api/projects/:team_id/business_knowledge/libraries/': [],
            },
        }),
        (Story) => (
            <div className="w-120">
                <Story />
            </div>
        ),
    ],
}

export default meta

type Story = StoryObj<typeof NotionSourceForm>

export const Empty: Story = {}
