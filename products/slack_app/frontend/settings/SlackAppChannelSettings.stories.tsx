import { Meta, StoryObj } from '@storybook/react'

import { mswDecorator } from '~/mocks/browser'

import { SlackAppChannelSettings } from './SlackAppChannelSettings'
import { SLACK_INTEGRATIONS, slackAppSettingsResponse } from './slackAppSettingsStoryMocks'

const SLACK_APP_SETTINGS = slackAppSettingsResponse({ can_edit_workspace: false })

const SLACK_CHANNELS = {
    channels: [
        { id: 'C1', name: 'support', is_private: false, is_ext_shared: false, is_member: true },
        { id: 'C2', name: 'team-mobile', is_private: true, is_ext_shared: false, is_member: true },
        { id: 'C3', name: 'random', is_private: false, is_ext_shared: false, is_member: true },
        { id: 'C4', name: 'partner-acme', is_private: false, is_ext_shared: true, is_member: true },
        { id: 'C5', name: 'partner-globex', is_private: false, is_ext_shared: true, is_member: true },
    ],
    lastRefreshedAt: '2023-01-10T00:00:00Z',
}

const SLACK_INACTIVE = (): [number, Record<string, string>] => [
    400,
    {
        type: 'validation_error',
        code: 'slack_integration_inactive',
        detail: 'Your Slack connection is no longer active. Reconnect Slack to load channels.',
    },
]

function channelsDecorator(
    channels: Record<string, unknown>[],
    slackChannels: typeof SLACK_CHANNELS | typeof SLACK_INACTIVE = SLACK_CHANNELS
): ReturnType<typeof mswDecorator> {
    return mswDecorator({
        get: {
            '/api/environments/:team_id/integrations/': SLACK_INTEGRATIONS,
            '/api/projects/:team_id/integrations/': SLACK_INTEGRATIONS,
            '/api/projects/:team_id/slack_app_settings/:id/': SLACK_APP_SETTINGS,
            '/api/projects/:team_id/slack_app_settings/:id/channels/': { channels },
            '/api/projects/:team_id/slack_app_settings/:id/repositories/': {
                repositories: ['hedgebox/api', 'hedgebox/mobile', 'hedgebox/web'],
                github_connected: true,
            },
            '/api/environments/:team_id/integrations/:id/channels': slackChannels,
        },
    })
}

const meta: Meta<typeof SlackAppChannelSettings> = {
    title: 'Scenes-App/Slack app/Channel settings',
    component: SlackAppChannelSettings,
    parameters: { mockDate: '2023-01-10', testOptions: { snapshotBrowsers: [] } },
}
export default meta

type Story = StoryObj<typeof SlackAppChannelSettings>

export const WithChannels: Story = {
    decorators: [
        channelsDecorator([
            {
                slack_channel_id: 'C1',
                default_integration_id: 7,
                default_repository: 'hedgebox/web',
                untagged_question_mode: 'ask',
                task_instructions: 'Most work here is in the web app. Keep replies short.',
                updated_by_name: 'Jamie',
                updated_at: '2023-01-08T10:00:00Z',
                approved_at: null,
                approved_by_name: null,
            },
            {
                slack_channel_id: 'C2',
                default_integration_id: 8,
                default_repository: 'hedgebox/mobile',
                untagged_question_mode: null,
                task_instructions: null,
                updated_by_name: 'Alex',
                updated_at: '2023-01-09T10:00:00Z',
                approved_at: null,
                approved_by_name: null,
            },
            {
                slack_channel_id: 'C3',
                default_integration_id: null,
                default_repository: null,
                untagged_question_mode: 'never',
                task_instructions: null,
                updated_by_name: 'Sam',
                updated_at: '2022-12-20T10:00:00Z',
                approved_at: null,
                approved_by_name: null,
            },
            {
                slack_channel_id: 'C4',
                default_integration_id: 7,
                default_repository: null,
                untagged_question_mode: 'ask',
                updated_by_name: 'Jamie',
                updated_at: '2023-01-07T10:00:00Z',
                approved_at: '2023-01-06T10:00:00Z',
                approved_by_name: 'Robin',
            },
            {
                slack_channel_id: 'C5',
                default_integration_id: null,
                default_repository: null,
                untagged_question_mode: 'never',
                updated_by_name: 'Alex',
                updated_at: '2023-01-05T10:00:00Z',
                approved_at: null,
                approved_by_name: null,
            },
        ]),
    ],
}

export const Empty: Story = {
    decorators: [channelsDecorator([])],
}

export const SlackDisconnected: Story = {
    decorators: [channelsDecorator([], SLACK_INACTIVE)],
}
