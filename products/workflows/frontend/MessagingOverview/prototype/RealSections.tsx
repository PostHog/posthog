// PROTOTYPE (throwaway): the real views each layout drills into. Nothing here is rebuilt: Reputation, Channels,
// the send calendar, templates and the opt-out, suppression and settings pages are the shipped components.
import { useActions, useValues } from 'kea'
import { useState } from 'react'

import { LemonSegmentedButton } from '@posthog/lemon-ui'

import { Settings } from 'scenes/settings/Settings'

import type { MessagingOverviewApi } from 'products/workflows/frontend/generated/api.schemas'

import { MessageChannels } from '../../Channels/MessageChannels'
import { OptOutScene } from '../../OptOuts/OptOutScene'
import { SendCalendar } from '../../SendCalendar/SendCalendar'
import { SuppressionScene } from '../../Suppression/SuppressionScene'
import { MessageTemplatesTable } from '../../TemplateLibrary/MessageTemplatesTable'
import { WorkflowsReputation } from '../../Workflows/Reputation/WorkflowsReputation'
import { MESSAGING_DATE_RANGES, MessagingDateRange, messagingOverviewLogic } from '../messagingOverviewLogic'
import { ActivityLog } from './ActivityLog'
import { HeroChart } from './HeroChart'
import { MessagesTable } from './MessagesTable'

export type SectionKey =
    | 'overview'
    | 'messages'
    | 'activity'
    | 'calendar'
    | 'templates'
    | 'health'
    | 'channels'
    | 'settings'
    | 'performance'

export const SECTION_LABELS: Record<SectionKey, string> = {
    overview: 'Overview',
    messages: 'Messages',
    activity: 'Activity',
    calendar: 'Calendar',
    templates: 'Templates',
    health: 'Health',
    channels: 'Channels',
    settings: 'Settings',
    performance: 'Performance',
}

export const SECTION_DESCRIPTIONS: Partial<Record<SectionKey, string>> = {
    activity: 'Every email sent from this project, across workflows, broadcasts and transactional email.',
    calendar: 'Planned and past sends of your broadcasts and scheduled workflows.',
    templates: 'Reusable email and push templates.',
    health: 'Sending reputation, limits and the signals behind them.',
    channels: 'Email domains, push credentials and SMS providers you send from.',
    settings: 'Opt-outs, the suppression list and messaging settings.',
    performance: 'How your messages move people from sent to converted.',
}

export function DateRangeToggle(): JSX.Element {
    const { params } = useValues(messagingOverviewLogic)
    const { setDateRange } = useActions(messagingOverviewLogic)
    return (
        <LemonSegmentedButton<MessagingDateRange>
            size="small"
            value={params.dateRange}
            onChange={setDateRange}
            options={MESSAGING_DATE_RANGES.map((range) => ({
                value: range,
                label: range,
                'data-attr': `prototype-date-range-${range}`,
            }))}
        />
    )
}

type SettingsTab = 'opt-outs' | 'suppression' | 'settings'

function SettingsSection(): JSX.Element {
    const [tab, setTab] = useState<SettingsTab>('opt-outs')
    return (
        <div className="flex flex-col gap-4" data-attr="prototype-settings">
            <LemonSegmentedButton<SettingsTab>
                size="small"
                value={tab}
                onChange={setTab}
                options={[
                    { value: 'opt-outs', label: 'Opt-outs' },
                    { value: 'suppression', label: 'Suppression list' },
                    { value: 'settings', label: 'Settings' },
                ]}
            />
            {tab === 'opt-outs' ? (
                <OptOutScene />
            ) : tab === 'suppression' ? (
                <SuppressionScene />
            ) : (
                <Settings
                    logicKey="workflowsMessagingSettings"
                    sectionId="environment-workflows"
                    handleLocally
                    hideSections
                />
            )}
        </div>
    )
}

export function RealSection({
    section,
    overview,
}: {
    section: SectionKey
    overview: MessagingOverviewApi
}): JSX.Element | null {
    switch (section) {
        case 'messages':
            return <MessagesTable overview={overview} />
        case 'activity':
            return <ActivityLog options={overview.filter_options} />
        case 'calendar':
            return <SendCalendar />
        case 'templates':
            return <MessageTemplatesTable />
        case 'health':
            return <WorkflowsReputation />
        case 'channels':
            return <MessageChannels />
        case 'settings':
            return <SettingsSection />
        case 'performance':
            return (
                <div className="flex flex-col gap-4">
                    <HeroChart overview={overview} height="h-96" />
                    <MessagesTable overview={overview} title="By message" />
                </div>
            )
        default:
            return null
    }
}
