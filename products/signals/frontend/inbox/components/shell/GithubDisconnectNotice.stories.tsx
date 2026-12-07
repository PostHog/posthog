import type { Meta, StoryObj } from '@storybook/react'
import { within } from '@testing-library/dom'

import { mswDecorator } from '~/mocks/browser'

import { expect } from 'storybook/test'

import type { InboxOnboardingStateApi } from '../../../generated/api.schemas'
import { mockScoutSuggestionSet } from '../../__mocks__/scoutConfigs'
import { GithubDisconnectNotice } from './GithubDisconnectNotice'

const disconnectId = '11111111-1111-4111-8111-111111111111'

function onboardingState(overrides: Partial<InboxOnboardingStateApi> = {}): InboxOnboardingStateApi {
    return {
        draft: null,
        completed_at: '2026-10-10T12:00:00Z',
        github_optional_available: false,
        github_disconnect_id: disconnectId,
        can_confirm_github_disconnect: false,
        ...overrides,
    }
}

function noticeMocks(state: InboxOnboardingStateApi): ReturnType<typeof mswDecorator> {
    return mswDecorator({
        get: {
            '/api/projects/:id/signals/onboarding/': state,
            '/api/projects/:id/signals/trial/': { enabled: false, grant_status: 'not_claimed' },
            '/api/projects/:id/signals/source_configs/': { results: [], next: null, count: 0 },
            '/api/projects/:id/vision/scanners/': { results: [], next: null, count: 0 },
            '/api/projects/:id/signals/scout/suggestions/': mockScoutSuggestionSet(),
            '/api/projects/:id/signals/scout/configs/': [],
            '/api/projects/:id/integrations/': { results: [], next: null, count: 0 },
        },
    })
}

const meta: Meta<typeof GithubDisconnectNotice> = {
    title: 'Scenes-App/Inbox/GithubDisconnectNotice',
    component: GithubDisconnectNotice,
    decorators: [noticeMocks(onboardingState())],
    parameters: {
        layout: 'padded',
        mockDate: '2026-10-14',
        testOptions: { snapshotBrowsers: [], waitForSelector: 'text=GitHub was disconnected' },
    },
}
export default meta

type Story = StoryObj<typeof GithubDisconnectNotice>

export const ReconnectOnly: Story = {
    play: async ({ canvasElement }) => {
        const canvas = within(canvasElement)
        await canvas.findByText('GitHub was disconnected')
        await canvas.findByText(
            'Research and scouts are paused. Reconnect GitHub to investigate code and open pull requests.'
        )
        await canvas.findByText('Reconnect GitHub')
        expect(canvas.queryByText('Continue without GitHub')).toBeNull()
    },
}

export const CanContinueWithoutGithub: Story = {
    decorators: [
        noticeMocks(
            onboardingState({
                github_optional_available: true,
                can_confirm_github_disconnect: true,
            })
        ),
    ],
    play: async ({ canvasElement }) => {
        const canvas = within(canvasElement)
        await canvas.findByText(
            'Research and scouts are paused. Continue using project data, or reconnect GitHub to investigate code and open pull requests.'
        )
        const continueButton = (await canvas.findByText('Continue without GitHub')).closest('button')
        expect(continueButton).toHaveAttribute('aria-disabled', 'false')
        await canvas.findByText('Reconnect GitHub')
    },
}
