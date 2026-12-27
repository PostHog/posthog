import type { Meta, StoryObj } from '@storybook/react'
import { useEffect } from 'react'

import { ToastProvider } from '@posthog/quill'

import type { SeasonalChecklistApi } from '../generated/api.schemas'
import { TodaySeasonalChecklist } from './TodaySeasonalChecklist'
import { todaySeasonalChecklistLogic } from './todaySeasonalChecklistLogic'

const checklist: SeasonalChecklistApi = {
    campaign: 'storybook-winter',
    title: 'Before you log off',
    description: 'Four things to set up so you hear about problems while you are away.',
    reason: 'Picked from the products you use most: Error tracking, Feature flags, LLM analytics',
    badge: 'Seasonal',
    bubble: '4 things before you log off',
    done_title: 'You’re all set',
    done_description: 'If something breaks while you are away, you will hear about it first.',
    accessories: ['xmas-hat', 'xmas-scarf'],
    snow: false,
    lights: true,
    completed_keys: [],
    dismissed: false,
    items: [
        {
            key: 'alerts',
            title: 'Get alerted when a key metric drops',
            description: 'Add an alert to the metric you check most. It checks the metric every hour.',
            icon: 'bell',
            action: { kind: 'ask_ai', prompt: 'Add an alert to my most viewed insight.' },
            done: null,
            choices: [
                {
                    key: 'insight:abc123',
                    title: 'Weekly signups',
                    detail: 'Pinned',
                    path: '/insights/abc123/alerts?alert_id=new',
                    button_text: 'Add an alert',
                    done: false,
                },
                {
                    key: 'insight:def456',
                    title: 'Revenue',
                    detail: 'On your dashboard',
                    path: '/insights/def456/alerts?alert_id=new',
                    button_text: 'Alert on',
                    done: true,
                },
            ],
            choices_title: 'Your key insights',
        },
        {
            key: 'errors',
            title: 'Hear about new errors first',
            description: 'Send each new exception to Slack.',
            icon: 'bug',
            action: { kind: 'open_page', path: '/error_tracking/configuration/alerting', button_text: 'Set up alerts' },
            done: null,
            choices: [],
            choices_title: null,
        },
        {
            key: 'flags',
            title: 'Review your flags before you go',
            description: 'Pause or schedule the flags you are still rolling out.',
            icon: 'toggle',
            action: { kind: 'open_page', path: '/feature_flags', button_text: 'Review flags' },
            done: null,
            choices: [],
            choices_title: null,
        },
        {
            key: 'mcp',
            title: 'Ask PostHog from your phone',
            description: 'Connect PostHog to the Claude app.',
            icon: 'plug',
            action: { kind: 'ask_ai', prompt: 'Help me connect PostHog to the Claude app.' },
            done: true,
            choices: [],
            choices_title: null,
        },
    ],
}

const meta = {
    title: 'Scenes-App/Today/Seasonal checklist',
    parameters: {
        layout: 'fullscreen',
        testOptions: { snapshotBrowsers: [] },
    },
    render: () => (
        <ToastProvider>
            <main className="h-screen overflow-auto">
                <div data-quill className="mx-auto h-full max-w-[720px]">
                    <TodaySeasonalChecklist checklist={checklist} />
                </div>
            </main>
        </ToastProvider>
    ),
} satisfies Meta

export default meta
type Story = StoryObj<{}>

export const HogOnThePage: Story = {}

function OpenChecklist(): JSX.Element {
    useEffect(() => {
        const logic = todaySeasonalChecklistLogic({ checklist })
        const unmount = logic.mount()
        logic.actions.openChecklist()
        return unmount
    }, [])
    return meta.render()
}

export const ChecklistOpen: Story = {
    render: () => <OpenChecklist />,
}
