import type { Meta, StoryObj } from '@storybook/react'
import { useEffect } from 'react'

import { FEATURE_FLAGS } from 'lib/constants'

import { mswDecorator } from '~/mocks/browser'

import { inboxExistingOrgSlackBannerLogic } from '../logics/inboxExistingOrgSlackBannerLogic'
import { InboxExistingOrgSlackBanner } from './InboxExistingOrgSlackBanner'

const COMPLETED_AT = '2026-10-01T12:00:00Z'

function bannerMocks(overrides?: { integrations?: () => [number, unknown] }): ReturnType<typeof mswDecorator> {
    return mswDecorator({
        get: {
            '/api/projects/:id/signals/onboarding/': {
                draft: null,
                completed_at: COMPLETED_AT,
                slack_prompt: null,
                existing_org_slack_prompt_eligible: true,
            },
            '/api/projects/:id/integrations/':
                overrides?.integrations ?? (() => [200, { results: [], next: null, count: 0 }]),
        },
    })
}

function BannerWithState({
    trigger,
    narrow = false,
}: {
    trigger?: 'waiting' | 'connected'
    narrow?: boolean
}): JSX.Element {
    useEffect(() => {
        if (!trigger) {
            return
        }
        const timer = window.setTimeout(() => {
            const mounted = inboxExistingOrgSlackBannerLogic.findMounted()
            if (!mounted) {
                return
            }
            if (trigger === 'waiting') {
                mounted.actions.connectSlackClicked()
            } else if (trigger === 'connected') {
                mounted.actions.handleSlackConnected()
            }
        }, 50)
        return () => window.clearTimeout(timer)
    }, [trigger])

    return (
        <div className={narrow ? 'w-[390px] p-4' : 'mx-auto max-w-4xl p-6'}>
            <InboxExistingOrgSlackBanner />
        </div>
    )
}

const meta: Meta<typeof InboxExistingOrgSlackBanner> = {
    title: 'Scenes-App/Inbox/Existing org Slack banner',
    component: InboxExistingOrgSlackBanner,
    parameters: {
        layout: 'fullscreen',
        mockDate: '2026-10-14',
        featureFlags: [FEATURE_FLAGS.SELF_DRIVING_SLACK_PROMPT_EXISTING],
        testOptions: { snapshotBrowsers: [] },
    },
    beforeEach: () => {
        window.localStorage.clear()
    },
}

export default meta
type Story = StoryObj<typeof meta>

export const Prompt: Story = {
    render: () => <BannerWithState />,
    decorators: [bannerMocks()],
}

export const PromptNarrow: Story = {
    name: 'Prompt (390px)',
    render: () => <BannerWithState narrow />,
    decorators: Prompt.decorators,
}

export const WaitingForSlack: Story = {
    name: 'Waiting for Slack',
    render: () => <BannerWithState trigger="waiting" />,
    decorators: Prompt.decorators,
}

export const Connected: Story = {
    render: () => <BannerWithState trigger="connected" />,
    decorators: Prompt.decorators,
}

export const CouldNotLoad: Story = {
    name: 'Could not load',
    render: () => <BannerWithState />,
    decorators: [
        bannerMocks({
            integrations: () => [503, { detail: 'Service unavailable' }],
        }),
    ],
}
