import { useActions, useValues } from 'kea'

import { LemonTableColumn } from '@posthog/lemon-ui'

import { SceneSection } from '~/layout/scenes/components/SceneSection'

import {
    PlatformAlertConfigurationApi,
    PlatformAlertConfigurationSourceKindEnumApi,
    WarehouseAlertGroupByEnumApi,
} from 'products/alerts_platform/frontend/generated/api.schemas'
import { SourceKindAlertsTable } from 'products/alerts_platform/frontend/sourceKindAlerts/SourceKindAlertsTable'

import {
    WarehouseAlertsProps,
    alertGroupBy,
    emailsProjectMembers,
    warehouseAlertListProps,
} from './warehouseAlertConfig'
import { WarehouseAlertModal } from './WarehouseAlertModal'
import { WarehouseAlertEntry, warehouseAlertModalLogic } from './warehouseAlertModalLogic'
import { warehouseAlertTargetsLogic } from './warehouseAlertTargetsLogic'

const GROUP_BY_COLUMN: LemonTableColumn<PlatformAlertConfigurationApi, any> = {
    title: 'One alert',
    key: 'group_by',
    render: (_, alert) => (alertGroupBy(alert) === WarehouseAlertGroupByEnumApi.Schema ? 'Per table' : 'Per source'),
}

const EMAILS_MEMBERS_COLUMN: LemonTableColumn<PlatformAlertConfigurationApi, any> = {
    title: 'Emails members',
    key: 'email',
    render: (_, alert) => (emailsProjectMembers(alert) ? 'Yes' : 'No'),
}

export interface WarehouseAlertsSectionProps extends WarehouseAlertsProps {
    /** Where the section sits, recorded on the events it sends. */
    entry: WarehouseAlertEntry
}

export function WarehouseAlertsSection({ entry, ...logicProps }: WarehouseAlertsSectionProps): JSX.Element {
    const { targetLabels } = useValues(warehouseAlertTargetsLogic({ kind: logicProps.kind }))
    const { openForCreate, openForEdit } = useActions(warehouseAlertModalLogic(logicProps))

    const isSourceAlert = logicProps.kind === PlatformAlertConfigurationSourceKindEnumApi.WarehouseSource
    const createTargets = logicProps.targetId ? [logicProps.targetId] : []

    return (
        <SceneSection
            title="Alerts"
            description={
                isSourceAlert
                    ? 'Get notified by email, Slack, PagerDuty or a webhook when a source fails to sync.'
                    : 'Get notified by email, Slack, PagerDuty or a webhook when a destination fails to receive synced rows.'
            }
        >
            <SourceKindAlertsTable
                logicProps={warehouseAlertListProps(logicProps.kind, logicProps.targetId, targetLabels)}
                noun={isSourceAlert ? 'source' : 'destination'}
                extraColumns={isSourceAlert ? [GROUP_BY_COLUMN, EMAILS_MEMBERS_COLUMN] : [EMAILS_MEMBERS_COLUMN]}
                onOpen={(alert) => openForEdit(entry, alert)}
                onNew={() => openForCreate(entry, createTargets)}
            />
            <WarehouseAlertModal {...logicProps} />
        </SceneSection>
    )
}
