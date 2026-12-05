import type { Meta, StoryObj } from '@storybook/react'
import { useEffect } from 'react'

import { mswDecorator } from '~/mocks/browser'

import { mockScoutConfigs, mockScoutSuggestionSet } from '../../__mocks__/scoutConfigs'
import { inboxActivationSlackPromptLogic } from '../../logics/inboxActivationSlackPromptLogic'
import { InboxActivationPanel } from './InboxActivationPanel'

const COMPLETED_AT = '2026-10-14T12:00:00Z'

const generalScout = {
    ...mockScoutConfigs[0],
    skill_name: 'signals-scout-general',
    enabled: true,
    emit: true,
    scout_origin: 'canonical',
}

function basePanelMocks(overrides: {
    slackPrompt: {
        show_prompt: boolean
    } | null
    integrations?: () => [number, unknown]
}): ReturnType<typeof mswDecorator> {
    return mswDecorator({
        get: {
            '/api/projects/:id/signals/onboarding/': {
                draft: null,
                completed_at: COMPLETED_AT,
                jobs: { scout: 'started', recommendations: 'skipped' },
                first_report: { status: 'running' },
                slack_prompt: overrides.slackPrompt,
            },
            '/api/projects/:id/signals/scout/suggestions/': mockScoutSuggestionSet({
                generated_at: null,
                items: [],
            }),
            '/api/projects/:id/signals/scout/configs/': [generalScout],
            '/api/projects/:id/signals/source_configs/': { results: [], next: null, count: 0 },
            '/api/projects/:id/vision/scanners/': { results: [], next: null, count: 0 },
            '/api/projects/:id/integrations/':
                overrides.integrations ?? (() => [200, { results: [], next: null, count: 0 }]),
        },
    })
}

function PanelWithSlackPromptState({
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
            const mounted = inboxActivationSlackPromptLogic.findMounted()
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
            <InboxActivationPanel />
        </div>
    )
}

const meta: Meta<typeof InboxActivationPanel> = {
    title: 'Scenes-App/Inbox/Activation panel Slack prompt',
    component: InboxActivationPanel,
    parameters: {
        layout: 'fullscreen',
        mockDate: '2026-10-14',
        testOptions: { snapshotBrowsers: [] },
    },
    beforeEach: () => {
        window.localStorage.clear()
    },
}

export default meta
type Story = StoryObj<typeof meta>

export const Prompt: Story = {
    render: () => <PanelWithSlackPromptState />,
    decorators: [
        basePanelMocks({
            slackPrompt: { show_prompt: true },
        }),
    ],
}

export const PromptNarrow: Story = {
    name: 'Prompt (390px)',
    render: () => <PanelWithSlackPromptState narrow />,
    decorators: Prompt.decorators,
}

export const WaitingForSlack: Story = {
    name: 'Waiting for Slack',
    render: () => <PanelWithSlackPromptState trigger="waiting" />,
    decorators: Prompt.decorators,
}

export const Connected: Story = {
    name: 'Connected',
    render: () => <PanelWithSlackPromptState trigger="connected" />,
    decorators: [
        basePanelMocks({
            slackPrompt: { show_prompt: false },
        }),
    ],
}

export const ConnectedNarrow: Story = {
    name: 'Connected (390px)',
    render: () => <PanelWithSlackPromptState trigger="connected" narrow />,
    decorators: Connected.decorators,
}

export const CouldNotLoad: Story = {
    name: 'Could not load',
    render: () => <PanelWithSlackPromptState />,
    decorators: [
        basePanelMocks({
            slackPrompt: { show_prompt: true },
            integrations: () => [503, { detail: 'Service unavailable' }],
        }),
    ],
}
