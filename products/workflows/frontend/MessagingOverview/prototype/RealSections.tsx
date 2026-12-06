// PROTOTYPE (throwaway): the views behind each tab. The send calendar, templates, settings and webhooks are the
// shipped components; Messages, Activity, Audience, Health and Channels are the Round 2 prototype views.
import { useActions, useValues } from 'kea'

import { IconArrowRight } from '@posthog/icons'
import { LemonButton, LemonSegmentedButton } from '@posthog/lemon-ui'

import { Settings } from 'scenes/settings/Settings'

import type { MessagingOverviewApi } from 'products/workflows/frontend/generated/api.schemas'

import { SendCalendar } from '../../SendCalendar/SendCalendar'
import { MessageTemplatesTable } from '../../TemplateLibrary/MessageTemplatesTable'
import { TransactionalWebhooks } from '../../Transactional/webhooks/TransactionalWebhooks'
import { MESSAGING_DATE_RANGES, MessagingDateRange, messagingOverviewLogic } from '../messagingOverviewLogic'
import { ActivityLog } from './ActivityLog'
import { AudienceSection } from './audience/AudienceSection'
import { ChannelsSection } from './channels/ChannelsSection'
import { HealthSection } from './health/HealthSection'
import { MessagesTable } from './MessagesTable'
import { setPrototypeParams } from './prototypeParams'

export type SectionKey =
    | 'overview'
    | 'messages'
    | 'activity'
    | 'audience'
    | 'calendar'
    | 'templates'
    | 'health'
    | 'channels'
    | 'settings'

export const SECTION_LABELS: Record<SectionKey, string> = {
    overview: 'Overview',
    messages: 'Messages',
    activity: 'Activity',
    audience: 'Audience',
    calendar: 'Calendar',
    templates: 'Templates',
    health: 'Health',
    channels: 'Channels',
    settings: 'Settings',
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

function SettingsSection(): JSX.Element {
    return (
        <div className="flex flex-col gap-6" data-attr="prototype-settings">
            <div className="flex flex-wrap items-center gap-2 rounded-lg border bg-surface-secondary px-4 py-2.5 text-sm">
                <span className="text-secondary">Opt-out topics and the suppression list moved to Audience.</span>
                <LemonButton
                    size="xsmall"
                    type="secondary"
                    sideIcon={<IconArrowRight />}
                    onClick={() => setPrototypeParams({ section: 'audience', sub: 'topics' }, { push: true })}
                    data-attr="prototype-settings-audience-hint"
                >
                    Open Audience
                </LemonButton>
            </div>
            <Settings
                logicKey="workflowsMessagingSettings"
                sectionId="environment-workflows"
                handleLocally
                hideSections
            />
            <section className="flex flex-col gap-2" data-attr="prototype-settings-webhooks">
                <h3 className="m-0 text-base font-semibold">Delivery webhooks</h3>
                <TransactionalWebhooks />
            </section>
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
        case 'audience':
            return <AudienceSection />
        case 'calendar':
            return <SendCalendar />
        case 'templates':
            return <MessageTemplatesTable />
        case 'health':
            return <HealthSection />
        case 'channels':
            return <ChannelsSection />
        case 'settings':
            return <SettingsSection />
        default:
            return null
    }
}
