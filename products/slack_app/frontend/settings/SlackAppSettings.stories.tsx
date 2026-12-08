import { Meta, StoryObj } from '@storybook/react'

import { mswDecorator } from '~/mocks/browser'

import type { SlackAppPersonalSettingsApi } from '../generated/api.schemas'
import { SlackAppSettings } from './SlackAppSettings'
import { SLACK_INTEGRATIONS, slackAppSettingsResponse } from './slackAppSettingsStoryMocks'

function settingsDecorator(personal: Partial<SlackAppPersonalSettingsApi>): ReturnType<typeof mswDecorator> {
    return mswDecorator({
        get: {
            '/api/environments/:team_id/integrations/': SLACK_INTEGRATIONS,
            '/api/projects/:team_id/integrations/': SLACK_INTEGRATIONS,
            '/api/projects/:team_id/slack_app_settings/:id/': slackAppSettingsResponse({ personal }),
            '/api/projects/:team_id/slack_app_settings/:id/channels/': { channels: [] },
            '/api/environments/:team_id/integrations/:id/channels': {
                channels: [{ id: 'C1', name: 'support', is_private: false, is_ext_shared: false, is_member: true }],
                lastRefreshedAt: '2023-01-01T00:00:00Z',
            },
        },
    })
}

const meta: Meta<typeof SlackAppSettings> = {
    title: 'Scenes-App/Slack app/Settings',
    component: SlackAppSettings,
    parameters: { mockDate: '2023-01-01', testOptions: { snapshotBrowsers: [] } },
}
export default meta

type Story = StoryObj<typeof SlackAppSettings>

export const Linked: Story = {
    decorators: [settingsDecorator({})],
}

export const NotLinked: Story = {
    decorators: [settingsDecorator({ slack_user_id: null })],
}

export const ChatGPTPlanConnected: Story = {
    decorators: [settingsDecorator({ chatgpt_apps_mode: 'until_join' })],
}
