import { Meta, StoryObj } from '@storybook/react'

import { mswDecorator } from '~/mocks/browser'

import { SLACK_INTEGRATIONS, slackAppSettingsResponse } from './slackAppSettingsStoryMocks'
import { SlackAppWorkspaceSettings } from './SlackAppWorkspaceSettings'

function settingsDecorator(
    canEditWorkspace: boolean,
    externalChannelsEnabled: boolean
): ReturnType<typeof mswDecorator> {
    return mswDecorator({
        get: {
            '/api/environments/:team_id/integrations/': SLACK_INTEGRATIONS,
            '/api/projects/:team_id/integrations/': SLACK_INTEGRATIONS,
            '/api/projects/:team_id/slack_app_settings/:id/': slackAppSettingsResponse({
                can_edit_workspace: canEditWorkspace,
                workspace: {
                    external_channels_enabled: externalChannelsEnabled,
                    untagged_question_mode: externalChannelsEnabled ? null : 'never',
                },
                personal: { project_options: [] },
            }),
        },
    })
}

const meta: Meta<typeof SlackAppWorkspaceSettings> = {
    title: 'Scenes-App/Slack app/Workspace settings',
    component: SlackAppWorkspaceSettings,
    parameters: { mockDate: '2023-01-01', testOptions: { snapshotBrowsers: [] } },
}
export default meta

type Story = StoryObj<typeof SlackAppWorkspaceSettings>

export const Admin: Story = {
    decorators: [settingsDecorator(true, false)],
}

export const Member: Story = {
    decorators: [settingsDecorator(false, true)],
}
