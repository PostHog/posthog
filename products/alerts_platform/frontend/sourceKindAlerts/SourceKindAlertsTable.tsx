import { useActions, useValues } from 'kea'

import { IconPlusSmall } from '@posthog/icons'
import {
    LemonBanner,
    LemonButton,
    LemonCheckbox,
    LemonInput,
    LemonTable,
    LemonTableColumn,
    LemonTableColumns,
    LemonTag,
    Link,
} from '@posthog/lemon-ui'

import { AppMetricsSparkline } from 'lib/components/AppMetrics/AppMetricsSparkline'
import { MemberSelect } from 'lib/components/MemberSelect'
import { More } from 'lib/lemon-ui/LemonButton/More'
import { LemonMenuOverlay } from 'lib/lemon-ui/LemonMenu/LemonMenu'
import { createdByColumn, updatedAtColumn } from 'lib/lemon-ui/LemonTable/columnUtils'
import { LemonTableLink } from 'lib/lemon-ui/LemonTable/LemonTableLink'
import { capitalizeFirstLetter } from 'lib/utils/strings'

import { PlatformAlertConfigurationApi } from '../generated/api.schemas'
import { configurationStatus } from '../platformAlertFormat'
import { PlatformAlertStatusTag } from '../PlatformAlertStatusTag'
import { SourceKindAlertsLogicProps, dataAttrPrefix, sourceKindAlertsLogic, watchedIds } from './sourceKindAlertsLogic'
import { StackedDestinationIcons } from './StackedDestinationIcons'

// The alerts platform writes one app metric per notification it sends, under the alert configuration's id.
const ALERT_APP_SOURCE = 'alert'
const ALERT_METRIC_LABELS: Record<string, string> = { success: 'Sent', failure: 'Failed' }

export interface SourceKindAlertsTableProps {
    logicProps: SourceKindAlertsLogicProps
    noun: string
    extraColumns?: LemonTableColumn<PlatformAlertConfigurationApi, any>[]
    onOpen: (alert: PlatformAlertConfigurationApi) => void
    onNew: () => void
    newAlertDisabledReason?: string
}

export function SourceKindAlertsTable({
    logicProps,
    noun,
    extraColumns = [],
    onOpen,
    onNew,
    newAlertDisabledReason,
}: SourceKindAlertsTableProps): JSX.Element {
    const logic = sourceKindAlertsLogic(logicProps)
    const {
        alerts,
        alertsLoading,
        alertsFailed,
        alertsUnavailable,
        deletingAlertId,
        togglingAlertId,
        filters,
        filteredAlerts,
        hiddenAlertCount,
    } = useValues(logic)
    const { loadAlerts, deleteAlert, toggleAlertEnabled, setFilters, resetFilters } = useActions(logic)

    const attr = dataAttrPrefix(logicProps.analyticsNoun)

    const describeWatches = (alert: PlatformAlertConfigurationApi): string => {
        const ids = watchedIds(alert, logicProps.watchedIdsKey)
        if (ids.length === 0) {
            return `All ${noun}s`
        }
        // A deleted item has no label any more, so it reads as its id.
        return ids.map((id) => logicProps.targetLabels?.[id] ?? id).join(', ')
    }

    const columns: LemonTableColumns<PlatformAlertConfigurationApi> = [
        {
            title: '',
            width: 0,
            render: (_, alert) => <StackedDestinationIcons types={alert.destination_types} />,
        },
        {
            title: 'Name',
            key: 'name',
            sticky: true,
            sorter: (a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: 'base', numeric: true }),
            render: (_, alert) => (
                <LemonTableLink
                    title={
                        <>
                            <Link subtle onClick={() => onOpen(alert)} data-attr={`${attr}-row-open`}>
                                {alert.name}
                            </Link>
                            <LemonTag size="small" type="muted">
                                {capitalizeFirstLetter(noun)}
                            </LemonTag>
                        </>
                    }
                    description={describeWatches(alert)}
                    truncateDescription
                />
            ),
        },
        ...extraColumns,
        createdByColumn() as unknown as LemonTableColumn<PlatformAlertConfigurationApi, any>,
        updatedAtColumn() as LemonTableColumn<PlatformAlertConfigurationApi, any>,
        {
            title: 'Last 7 days',
            tooltip: 'Notifications sent and failed each day',
            width: 0,
            render: (_, alert) => (
                <AppMetricsSparkline
                    logicKey={`${attr}-sparkline-${alert.id}`}
                    metricLabels={ALERT_METRIC_LABELS}
                    forceParams={{
                        appSource: ALERT_APP_SOURCE,
                        appSourceId: alert.id,
                        metricKind: ['success', 'failure'],
                        breakdownBy: 'metric_kind',
                        interval: 'day',
                        dateFrom: '-7d',
                    }}
                />
            ),
        },
        {
            title: 'Status',
            key: 'status',
            width: 0,
            sorter: (a, b) => Number(b.enabled) - Number(a.enabled),
            render: (_, alert) => <PlatformAlertStatusTag status={configurationStatus(alert)} />,
        },
        {
            width: 0,
            render: (_, alert) => (
                <More
                    overlay={
                        <LemonMenuOverlay
                            items={[
                                {
                                    label: 'Edit',
                                    onClick: () => onOpen(alert),
                                    'data-attr': `${attr}-row-edit`,
                                },
                                {
                                    label: alert.enabled ? 'Pause' : 'Resume',
                                    onClick: () => toggleAlertEnabled(alert, !alert.enabled),
                                    disabledReason: togglingAlertId === alert.id ? 'Updating this alert' : undefined,
                                    'data-attr': `${attr}-row-toggle`,
                                },
                                {
                                    label: 'Delete',
                                    status: 'danger' as const,
                                    onClick: () => deleteAlert(alert),
                                    disabledReason: deletingAlertId === alert.id ? 'Deleting this alert' : undefined,
                                    'data-attr': `${attr}-row-delete`,
                                },
                            ]}
                        />
                    }
                />
            ),
        },
    ]

    if (alertsUnavailable) {
        return <LemonBanner type="info">Alerts aren't available for this project yet.</LemonBanner>
    }

    if (alertsFailed) {
        return (
            <LemonBanner
                type="error"
                action={{
                    children: 'Retry',
                    onClick: () => loadAlerts(),
                    loading: alertsLoading,
                    'data-attr': `${attr}s-retry`,
                }}
            >
                Couldn't load alerts. Try again in a moment.
            </LemonBanner>
        )
    }

    const hasAlerts = (alerts ?? []).length > 0

    return (
        <div className="flex flex-col gap-4">
            <div className="flex flex-wrap gap-2 items-center">
                <LemonInput
                    type="search"
                    placeholder="Search..."
                    value={filters.search}
                    onChange={(search) => setFilters({ search })}
                />
                <div className="flex-1" />
                <div className="flex flex-col xl:flex-row items-center gap-0.5 xl:gap-2 shrink-0">
                    <span className="text-xs xl:text-sm">Created by:</span>
                    <MemberSelect
                        value={filters.createdBy}
                        onChange={(user) => setFilters({ createdBy: user?.uuid || null })}
                    />
                </div>
                <LemonCheckbox
                    label="Show paused"
                    bordered
                    size="small"
                    checked={filters.showPaused}
                    onChange={(showPaused) => setFilters({ showPaused: !!showPaused })}
                />
                <LemonButton
                    type="primary"
                    size="small"
                    icon={<IconPlusSmall />}
                    onClick={onNew}
                    disabledReason={newAlertDisabledReason}
                    data-attr={`${attr}-new`}
                >
                    New alert
                </LemonButton>
            </div>
            <LemonTable
                dataSource={filteredAlerts}
                columns={columns}
                size="small"
                loading={alertsLoading || alerts === null}
                rowKey="id"
                nouns={['alert', 'alerts']}
                emptyState={
                    hasAlerts ? (
                        <>
                            No alerts matching filters. <Link onClick={() => resetFilters()}>Clear filters</Link>
                        </>
                    ) : logicProps.targetId ? (
                        `No alerts watch this ${noun} yet.`
                    ) : (
                        `No ${noun} alerts yet. Create one to hear about failures.`
                    )
                }
                footer={
                    hiddenAlertCount > 0 && (
                        <div className="p-3 text-secondary">
                            {hiddenAlertCount} paused.{' '}
                            <Link onClick={() => setFilters({ showPaused: true })}>Show all</Link>
                        </div>
                    )
                }
            />
        </div>
    )
}
