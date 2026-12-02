import { useActions, useValues } from 'kea'

import { LemonButton } from '@posthog/lemon-ui'

import { PlatformAlertConfigurationApi } from './generated/api.schemas'
import { PlatformAlertConfigurationDetails } from './PlatformAlertConfigurationDetails'
import { PlatformAlertDrawerEmptyState } from './PlatformAlertDrawerEmptyState'
import { PlatformAlertDrawerSection } from './PlatformAlertDrawerSection'
import { platformAlertLogic } from './platformAlertLogic'
import { PlatformAlertRuleMetadata } from './PlatformAlertRuleMetadata'
import { PlatformAlertRuleMetadataModal } from './PlatformAlertRuleMetadataModal'

export function PlatformAlertDrawerConfiguration({
    configuration,
}: {
    configuration: PlatformAlertConfigurationApi
}): JSX.Element {
    const { canEditRuleMetadata } = useValues(platformAlertLogic)
    const { openRuleMetadataModal } = useActions(platformAlertLogic)
    const hasRuleMetadata =
        Object.keys(configuration.labels).length > 0 || Object.keys(configuration.annotations).length > 0

    const addButton = (label: string, dataAttr: string): JSX.Element | undefined =>
        canEditRuleMetadata ? (
            <LemonButton type="secondary" size="small" onClick={openRuleMetadataModal} data-attr={dataAttr}>
                {label}
            </LemonButton>
        ) : undefined

    return (
        <div className="flex flex-col gap-4">
            <PlatformAlertDrawerSection title="Configuration">
                <PlatformAlertConfigurationDetails configuration={configuration} />
            </PlatformAlertDrawerSection>
            <PlatformAlertDrawerSection
                title="Labels and annotations"
                actions={
                    hasRuleMetadata && canEditRuleMetadata ? (
                        <LemonButton
                            size="small"
                            onClick={openRuleMetadataModal}
                            data-attr="platform-alert-drawer-rule-metadata-edit"
                        >
                            Edit
                        </LemonButton>
                    ) : undefined
                }
            >
                {hasRuleMetadata ? (
                    <PlatformAlertRuleMetadata configuration={configuration} />
                ) : (
                    <div className="flex flex-col gap-4">
                        <PlatformAlertDrawerEmptyState
                            title="No labels"
                            action={addButton('Add labels', 'platform-alert-drawer-add-labels')}
                        >
                            Routes pick alerts by their labels, so this alert only reaches its own destinations.
                        </PlatformAlertDrawerEmptyState>
                        <PlatformAlertDrawerEmptyState
                            title="No annotations"
                            action={addButton('Add annotations', 'platform-alert-drawer-add-annotations')}
                        >
                            Annotations travel with each notification, such as a summary or a runbook link.
                        </PlatformAlertDrawerEmptyState>
                    </div>
                )}
                <PlatformAlertRuleMetadataModal />
            </PlatformAlertDrawerSection>
        </div>
    )
}
