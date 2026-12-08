import { Meta, StoryObj } from '@storybook/react'

import { mswDecorator } from '~/mocks/browser'

import { SlackAppPersonalSettings } from './SlackAppPersonalSettings'
import {
    DEFAULT_REACTIONS,
    NO_REACTION_CHOICES,
    SLACK_INTEGRATIONS,
    slackAppSettingsResponse,
} from './slackAppSettingsStoryMocks'
import { SlackAppWorkspaceSettings } from './SlackAppWorkspaceSettings'

// An inline image, so the story loads no file from outside Storybook.
const HOG_EMOJI =
    'data:image/svg+xml;utf8,<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20"><circle cx="10" cy="10" r="9" fill="%23f9bd2b"/></svg>'

const WORKSPACE_EFFECTIVE = { ...DEFAULT_REACTIONS, working: { emoji: 'hog-thinking', enabled: true } }

function settingsDecorator({
    canEditWorkspace,
    customEmojiStatus,
}: {
    canEditWorkspace: boolean
    customEmojiStatus: 'loaded' | 'missing_scope'
}): ReturnType<typeof mswDecorator> {
    return mswDecorator({
        get: {
            '/api/environments/:team_id/integrations/': SLACK_INTEGRATIONS,
            '/api/projects/:team_id/integrations/': SLACK_INTEGRATIONS,
            '/api/projects/:team_id/slack_app_settings/:id/': slackAppSettingsResponse({
                can_edit_workspace: canEditWorkspace,
                reactions_configurable: true,
                workspace: {
                    reactions: { ...NO_REACTION_CHOICES, working: { emoji: 'hog-thinking', enabled: null } },
                    effective_reactions: WORKSPACE_EFFECTIVE,
                },
                personal: {
                    reactions: {
                        ...NO_REACTION_CHOICES,
                        done: { emoji: 'tada', enabled: true },
                        polite: { emoji: null, enabled: false },
                    },
                    effective_reactions: {
                        ...WORKSPACE_EFFECTIVE,
                        done: { emoji: 'tada', enabled: true },
                        polite: { emoji: 'orange_heart', enabled: false },
                    },
                    project_options: [],
                },
            }),
            '/api/projects/:team_id/slack_app_settings/:id/channels/': { channels: [] },
            '/api/projects/:team_id/slack_app_settings/:id/emoji/': {
                custom_emoji:
                    customEmojiStatus === 'loaded'
                        ? [{ name: 'hog-thinking', image_url: HOG_EMOJI, alias_for: null }]
                        : [],
                custom_emoji_status: customEmojiStatus,
            },
        },
    })
}

const meta: Meta = {
    title: 'Scenes-App/Slack app/Reaction settings',
    parameters: { mockDate: '2023-01-01', testOptions: { snapshotBrowsers: [] } },
}
export default meta

type Story = StoryObj

export const WorkspaceWithCustomEmoji: Story = {
    render: () => <SlackAppWorkspaceSettings />,
    decorators: [settingsDecorator({ canEditWorkspace: true, customEmojiStatus: 'loaded' })],
}

export const PersonalWithoutCustomEmojiScope: Story = {
    render: () => <SlackAppPersonalSettings />,
    decorators: [settingsDecorator({ canEditWorkspace: false, customEmojiStatus: 'missing_scope' })],
}
