import { IconClock, IconX } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { IconLink, IconOpenInNew } from 'lib/lemon-ui/icons'
import { copyToClipboard } from 'lib/utils/copyToClipboard'
import { urls } from 'scenes/urls'

import { iconForType } from '~/layout/panel-layout/ProjectTree/defaultTree'

import { PlatformAlertConfigurationApi } from './generated/api.schemas'
import { OptionalTimeLabel } from './OptionalTimeLabel'
import { SOURCE_KINDS, describeSchedule } from './platformAlertFormat'
import { PlatformAlertRowMenu } from './PlatformAlertRowMenu'
import { PlatformAlertStateSummary } from './PlatformAlertStateSummary'

export function PlatformAlertDrawerHeader({
    alertId,
    configuration,
    onClose,
}: {
    alertId: string
    configuration: PlatformAlertConfigurationApi | null
    onClose: () => void
}): JSX.Element {
    const source = configuration ? SOURCE_KINDS[configuration.source_kind] : null
    // The earliest group to start firing, so the alert reads as firing since then.
    const firingSince = configuration?.alerts
        .filter((alert) => alert.state === 'firing' && alert.firing_started_at)
        .map((alert) => alert.firing_started_at as string)
        .sort()[0]

    return (
        <>
            <div className="flex items-center gap-2">
                {source ? (
                    <span
                        className="group/colorful-product-icons colorful-product-icons-true flex shrink-0 text-xl"
                        role="img"
                        aria-label={`${source.label} alert`}
                    >
                        {iconForType(source.iconType)}
                    </span>
                ) : null}
                <h3 className="m-0 min-w-0 flex-1 truncate">{configuration?.name}</h3>
                <LemonButton
                    size="small"
                    icon={<IconOpenInNew />}
                    to={urls.platformAlert(alertId)}
                    tooltip="Open full page"
                    aria-label="Open full page"
                    data-attr="platform-alert-drawer-open-full-page"
                />
                <LemonButton
                    size="small"
                    icon={<IconLink />}
                    onClick={() => void copyToClipboard(window.location.href, 'link to this alert')}
                    tooltip="Copy link"
                    aria-label="Copy link"
                    data-attr="platform-alert-drawer-copy-link"
                />
                <LemonButton
                    size="small"
                    icon={<IconX />}
                    onClick={onClose}
                    tooltip="Close"
                    aria-label="Close"
                    data-attr="platform-alert-drawer-close"
                />
            </div>
            {configuration ? (
                <div className="flex flex-wrap items-center gap-x-6 gap-y-2">
                    <dl className="m-0 flex flex-wrap items-center gap-x-6 gap-y-1">
                        <div className="flex items-center gap-2">
                            <dt className="text-xs font-semibold uppercase text-secondary">State</dt>
                            <dd className="m-0">
                                <PlatformAlertStateSummary configuration={configuration} />
                            </dd>
                        </div>
                        {firingSince ? (
                            <div className="flex items-center gap-2">
                                <dt className="text-xs font-semibold uppercase text-secondary">Firing since</dt>
                                <dd className="m-0">
                                    <OptionalTimeLabel time={firingSince} fallback="" />
                                </dd>
                            </div>
                        ) : null}
                        <div className="flex items-center gap-2">
                            <dt className="text-xs font-semibold uppercase text-secondary">Schedule</dt>
                            <dd className="m-0 inline-flex items-center gap-1">
                                <IconClock className="shrink-0" />
                                {describeSchedule(configuration)}
                            </dd>
                        </div>
                    </dl>
                    <span className="flex-1" />
                    <PlatformAlertRowMenu configuration={configuration} />
                </div>
            ) : null}
        </>
    )
}
