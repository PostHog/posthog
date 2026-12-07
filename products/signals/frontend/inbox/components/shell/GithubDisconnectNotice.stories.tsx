import type { Meta, StoryObj } from '@storybook/react'
import { within } from '@testing-library/dom'

import { mswDecorator } from '~/mocks/browser'

import { expect } from 'storybook/test'

import type { InboxOnboardingStateApi } from '../../../generated/api.schemas'
import { GithubDisconnectNotice } from './GithubDisconnectNotice'

const baseState: InboxOnboardingStateApi = {
    draft: null,
    completed_at: '2026-11-01T12:00:00Z',
    github_optional_available: false,
    github_disconnect_id: '00000000-0000-0000-0000-000000000042',
    can_confirm_github_disconnect: false,
    notices: [],
}

const meta: Meta<typeof GithubDisconnectNotice> = {
    title: 'Scenes-App/Inbox/GithubDisconnectNotice',
    component: GithubDisconnectNotice,
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/signals/onboarding/': baseState,
            },
        }),
    ],
    parameters: {
        layout: 'padded',
        mockDate: '2026-11-06',
        testOptions: { waitForSelector: 'text=GitHub was disconnected' },
    },
}
export default meta

type Story = StoryObj<typeof GithubDisconnectNotice>

export const ReconnectOnly: Story = {
    play: async ({ canvasElement }) => {
        const canvas = within(canvasElement)
        await canvas.findByText('GitHub was disconnected')
        await canvas.findByText(
            'Research and scouts are paused. Reconnect GitHub to resume investigating code and opening pull requests.'
        )
        await canvas.findByText('Reconnect GitHub')
        expect(canvas.queryByText('Continue without GitHub')).toBeNull()
    },
}

export const WithContinueOption: Story = {
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/signals/onboarding/': {
                    ...baseState,
                    github_optional_available: true,
                    can_confirm_github_disconnect: true,
                },
            },
        }),
    ],
    play: async ({ canvasElement }) => {
        const canvas = within(canvasElement)
        await canvas.findByText('Continue without GitHub')
        await canvas.findByText('Reconnect GitHub')
    },
}
