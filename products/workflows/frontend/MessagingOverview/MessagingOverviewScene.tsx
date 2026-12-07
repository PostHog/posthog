import { useActions, useValues } from 'kea'

import { LemonBanner, LemonSegmentedButton, LemonSkeleton, LemonTabs } from '@posthog/lemon-ui'

import { SetupTaskId } from 'lib/components/ProductSetup'
import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { sceneConfigurations } from 'scenes/scenes'
import { Scene, SceneExport } from 'scenes/sceneTypes'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'
import { ProductKey } from '~/queries/schema/schema-general'

import type { MessagingOverviewApi } from 'products/workflows/frontend/generated/api.schemas'

import { ChannelSetupModal } from '../Channels/ChannelSetupModal'
import { PushTokenImportModal } from '../Channels/PushTokenImport/PushTokenImportModal'
import { SendCalendar } from '../SendCalendar/SendCalendar'
import { MessageTemplatesTable } from '../TemplateLibrary/MessageTemplatesTable'
import { useMessagingSurfaceArrival } from '../useMessagingSurfaceArrival'
import { MessagingDrawer } from './drawer/MessagingDrawer'
import { HUB_RANGES, HUB_SECTIONS, HubRange, HubSection, RANGE_LABELS } from './hubUrl'
import { MessagingNewMenu } from './MessagingNewMenu'
import { MessagingOnboarding } from './MessagingOnboarding'
import { messagingOverviewLogic } from './messagingOverviewLogic'
import { OverviewSection } from './overview/OverviewSection'
import { ActivitySection } from './sections/activity/ActivitySection'
import { AudienceSection } from './sections/audience/AudienceSection'
import { ChannelsSection } from './sections/channels/ChannelsSection'
import { HealthSection } from './sections/health/HealthSection'
import { MessagesSection } from './sections/messages/MessagesSection'
import { SettingsSection } from './sections/settings/SettingsSection'

export const scene: SceneExport = {
    component: MessagingOverviewScene,
    logic: messagingOverviewLogic,
    productKey: ProductKey.WORKFLOWS,
}

const SECTION_LABELS: Record<HubSection, string> = {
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

/** Sections that read the overview response. The rest load their own data. */
const NEEDS_OVERVIEW: ReadonlySet<HubSection> = new Set(['overview', 'messages', 'audience'])
/** Sections whose numbers follow the range picker. */
const USES_RANGE: ReadonlySet<HubSection> = new Set(['overview', 'messages', 'audience'])

function SectionContent({ section, overview }: { section: HubSection; overview: MessagingOverviewApi }): JSX.Element {
    switch (section) {
        case 'overview':
            return <OverviewSection overview={overview} />
        case 'messages':
            return <MessagesSection overview={overview} />
        case 'audience':
            return <AudienceSection overview={overview} />
        default:
            return <></>
    }
}

function OverviewGate({ section }: { section: HubSection }): JSX.Element {
    const { overview, overviewLoading, overviewFailed, overviewStale, hasNoMessages } =
        useValues(messagingOverviewLogic)
    const { refreshOverview } = useActions(messagingOverviewLogic)

    if (overviewFailed && !overviewLoading && (!overview || overviewStale)) {
        return (
            <div data-attr="messaging-hub-load-error">
                <LemonBanner
                    type="error"
                    action={{
                        children: 'Try again',
                        onClick: refreshOverview,
                        'data-attr': 'messaging-hub-load-retry',
                    }}
                >
                    Couldn't load your messages.
                </LemonBanner>
            </div>
        )
    }
    if (!overview) {
        return (
            <div className="flex flex-col gap-4" data-attr="messaging-hub-loading">
                <LemonSkeleton className="h-64 w-full" />
                <LemonSkeleton className="h-40 w-full" />
            </div>
        )
    }
    if (hasNoMessages && section === 'overview') {
        return <MessagingOnboarding />
    }
    return <SectionContent section={section} overview={overview} />
}

function HubRootModals(): JSX.Element {
    const { setupModalOpen, setupModalType, selectedIntegration } = useValues(integrationsLogic)
    const { closeSetupModal, markTaskAsCompleted } = useActions(integrationsLogic)
    return (
        <>
            <ChannelSetupModal
                isOpen={setupModalOpen}
                channelType={setupModalType}
                integration={selectedIntegration || undefined}
                onClose={closeSetupModal}
                onComplete={() => {
                    markTaskAsCompleted(SetupTaskId.SetUpFirstWorkflowChannel)
                    closeSetupModal()
                }}
            />
            <PushTokenImportModal />
            <MessagingDrawer />
        </>
    )
}

function MessagingHub(): JSX.Element {
    useMessagingSurfaceArrival(Scene.MessagingOverview, 'overview', true)
    const { hub, overview } = useValues(messagingOverviewLogic)
    const { setSection, setRange } = useActions(messagingOverviewLogic)

    const tabContent = (section: HubSection): JSX.Element => {
        switch (section) {
            case 'activity':
                return <ActivitySection overview={overview} />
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
                return NEEDS_OVERVIEW.has(section) ? <OverviewGate section={section} /> : <></>
        }
    }

    return (
        <SceneContent className="messaging-hub">
            <SceneTitleSection
                name={sceneConfigurations[Scene.MessagingOverview].name}
                description={sceneConfigurations[Scene.MessagingOverview].description}
                resourceType={{ type: sceneConfigurations[Scene.MessagingOverview].iconType || 'default_icon_type' }}
                actions={<MessagingNewMenu />}
            />
            <LemonTabs<HubSection>
                activeKey={hub.section}
                onChange={(section) => setSection(section)}
                data-attr="messaging-hub-tabs"
                rightSlot={
                    USES_RANGE.has(hub.section) ? (
                        <LemonSegmentedButton<HubRange>
                            size="xsmall"
                            value={hub.range}
                            onChange={setRange}
                            options={HUB_RANGES.map((range) => ({
                                value: range,
                                label: range,
                                tooltip: RANGE_LABELS[range],
                                'data-attr': `messaging-hub-range-${range}`,
                            }))}
                            data-attr="messaging-hub-range"
                        />
                    ) : undefined
                }
                tabs={HUB_SECTIONS.map((section) => ({
                    key: section,
                    label: SECTION_LABELS[section],
                    'data-attr': `messaging-hub-tab-${section}`,
                    content: tabContent(section),
                }))}
            />
            <HubRootModals />
        </SceneContent>
    )
}

export function MessagingOverviewScene(): JSX.Element {
    const { overviewEnabled } = useValues(messagingOverviewLogic)
    // Without the flag, the logic sends the person to Workflows, and nothing below mounts or loads.
    if (!overviewEnabled) {
        return (
            <SceneContent>
                <LemonSkeleton className="h-64 w-full" />
            </SceneContent>
        )
    }
    return <MessagingHub />
}
