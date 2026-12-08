import { useActions, useValues } from 'kea'
import { useState } from 'react'

import { LemonBanner, LemonTabs, Spinner } from '@posthog/lemon-ui'

import { LemonDrawer } from 'lib/lemon-ui/LemonDrawer/LemonDrawer'

import { PlatformAlertDrawerConfiguration } from './PlatformAlertDrawerConfiguration'
import { PlatformAlertDrawerHeader } from './PlatformAlertDrawerHeader'
import { PlatformAlertDrawerHistory } from './PlatformAlertDrawerHistory'
import { PlatformAlertDrawerNotifications } from './PlatformAlertDrawerNotifications'
import { PlatformAlertDrawerOverview } from './PlatformAlertDrawerOverview'
import { platformAlertLogic } from './platformAlertLogic'

type PlatformAlertDrawerTab = 'overview' | 'configuration' | 'notifications' | 'history'

export function PlatformAlertDrawerContent({
    alertId,
    onClose,
}: {
    alertId: string
    onClose: () => void
}): JSX.Element {
    const { configuration, configurationLoading, configurationError } = useValues(platformAlertLogic)
    const { loadConfiguration } = useActions(platformAlertLogic)
    const [activeTab, setActiveTab] = useState<PlatformAlertDrawerTab>('overview')

    return (
        <div className="flex h-full flex-col">
            <LemonDrawer.Header className="flex flex-col gap-3">
                <PlatformAlertDrawerHeader alertId={alertId} configuration={configuration} onClose={onClose} />
            </LemonDrawer.Header>
            <LemonDrawer.Content>
                {configuration ? (
                    <>
                        {configurationError && !configurationLoading ? (
                            <LemonBanner
                                type="error"
                                className="mb-2"
                                action={{
                                    children: 'Retry',
                                    onClick: () => loadConfiguration(),
                                    'data-attr': 'platform-alert-drawer-refresh-retry',
                                }}
                            >
                                Couldn't refresh this alert, so it shows what loaded last. Try again.
                            </LemonBanner>
                        ) : null}
                        <LemonTabs
                            activeKey={activeTab}
                            onChange={setActiveTab}
                            data-attr="platform-alert-drawer-tabs"
                            tabs={[
                                {
                                    key: 'overview',
                                    label: 'Overview',
                                    content: <PlatformAlertDrawerOverview configuration={configuration} />,
                                },
                                {
                                    key: 'configuration',
                                    label: 'Configuration',
                                    content: <PlatformAlertDrawerConfiguration configuration={configuration} />,
                                },
                                {
                                    key: 'notifications',
                                    label: 'Notifications',
                                    content: <PlatformAlertDrawerNotifications configuration={configuration} />,
                                },
                                {
                                    key: 'history',
                                    label: 'History',
                                    content: <PlatformAlertDrawerHistory configuration={configuration} />,
                                },
                            ]}
                        />
                    </>
                ) : configurationError && !configurationLoading ? (
                    <LemonBanner
                        type="error"
                        action={{
                            children: 'Retry',
                            onClick: () => loadConfiguration(),
                            'data-attr': 'platform-alert-drawer-retry',
                        }}
                    >
                        Couldn't load this alert. It may have been deleted, or you may not have access to its source.
                        Try again, or open another alert.
                    </LemonBanner>
                ) : (
                    <Spinner />
                )}
            </LemonDrawer.Content>
        </div>
    )
}
