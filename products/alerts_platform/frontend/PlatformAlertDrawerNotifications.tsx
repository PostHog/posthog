import { LemonButton } from '@posthog/lemon-ui'

import { PlatformAlertNotifications } from './destinations/PlatformAlertNotifications'
import { PlatformAlertConfigurationApi, PlatformAlertOwnerEnumApi } from './generated/api.schemas'
import { PlatformAlertDrawerSection } from './PlatformAlertDrawerSection'
import { SOURCE_KINDS, sourceAlertUrl } from './platformAlertFormat'
import { PlatformAlertRoutingSection } from './routing/PlatformAlertRoutingSection'

export function PlatformAlertDrawerNotifications({
    configuration,
}: {
    configuration: PlatformAlertConfigurationApi
}): JSX.Element {
    // A source-owned alert's product keeps its destinations, and the platform's destinations route answers 409.
    if (configuration.owner !== PlatformAlertOwnerEnumApi.Platform) {
        const sourceLabel = SOURCE_KINDS[configuration.source_kind].label
        const sourceUrl = sourceAlertUrl(configuration)
        return (
            <PlatformAlertDrawerSection title="Destinations">
                <div className="flex flex-col items-start gap-2">
                    <p className="m-0 text-secondary">
                        {sourceLabel} sends this alert's notifications. Change its destinations in {sourceLabel}.
                    </p>
                    {sourceUrl ? (
                        <LemonButton
                            type="secondary"
                            size="small"
                            to={sourceUrl}
                            data-attr="platform-alert-drawer-open-source"
                        >
                            Open in {sourceLabel}
                        </LemonButton>
                    ) : null}
                </div>
            </PlatformAlertDrawerSection>
        )
    }

    return (
        <div className="flex flex-col gap-4">
            <PlatformAlertDrawerSection title="Destinations on this alert">
                <PlatformAlertNotifications alertId={configuration.id} sourceKind={configuration.source_kind} />
            </PlatformAlertDrawerSection>
            <PlatformAlertRoutingSection configuration={configuration} />
        </div>
    )
}
