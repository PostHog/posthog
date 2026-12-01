import { useActions, useValues } from 'kea'

import { IconArrowRight } from '@posthog/icons'
import { LemonBanner, LemonTable, LemonTableColumns } from '@posthog/lemon-ui'

import { PlatformAlertConfigurationApi, PlatformAlertEventApi } from './generated/api.schemas'
import { OptionalTimeLabel } from './OptionalTimeLabel'
import { PlatformAlertDrawerEmptyState } from './PlatformAlertDrawerEmptyState'
import { PlatformAlertDrawerSection } from './PlatformAlertDrawerSection'
import { describeGroup } from './platformAlertFormat'
import { platformAlertHistoryLogic } from './platformAlertHistoryLogic'
import { PlatformAlertStateLabel } from './PlatformAlertStateLabel'

export function PlatformAlertDrawerHistory({
    configuration,
}: {
    configuration: PlatformAlertConfigurationApi
}): JSX.Element {
    const logic = platformAlertHistoryLogic({ id: configuration.id })
    const { events, eventsLoading, eventsLoadFailed } = useValues(logic)
    const { loadEvents } = useActions(logic)
    const rows = events?.filter((event) => event.previous_state !== event.state || event.error_message) ?? []
    const groupingKeys = configuration.grouping.keys ?? []

    const columns: LemonTableColumns<PlatformAlertEventApi> = [
        {
            title: 'Time',
            render: (_, event) => <OptionalTimeLabel time={event.occurred_at} fallback="" />,
        },
        {
            title: 'Group',
            render: (_, event) => {
                const group = configuration.alerts.find((alert) => alert.grouping_key === event.grouping_key)
                return (
                    <span className="break-all font-mono text-xs" translate="no">
                        {event.kind !== 'check'
                            ? 'Whole alert'
                            : group
                              ? describeGroup(group, groupingKeys)
                              : event.grouping_key || 'Ungrouped'}
                    </span>
                )
            },
        },
        {
            title: 'Change',
            render: (_, event) => (
                <div className="flex flex-col gap-0.5">
                    <span className="inline-flex items-center gap-1">
                        {event.previous_state !== event.state ? (
                            <>
                                <PlatformAlertStateLabel status={event.previous_state} />
                                <IconArrowRight className="shrink-0 text-secondary" />
                            </>
                        ) : null}
                        <PlatformAlertStateLabel status={event.state} />
                    </span>
                    {event.error_message ? (
                        <span className="break-words text-xs text-danger">{event.error_message}</span>
                    ) : null}
                </div>
            ),
        },
        {
            title: 'Value',
            align: 'right',
            render: (_, event) => (event.value === null ? null : event.value.toLocaleString()),
        },
    ]

    return (
        <PlatformAlertDrawerSection title="State changes">
            {eventsLoadFailed && !eventsLoading ? (
                <LemonBanner
                    type="error"
                    action={{
                        children: 'Retry',
                        onClick: () => loadEvents(),
                        'data-attr': 'platform-alert-drawer-history-retry',
                    }}
                >
                    Couldn't load this alert's history. Try again in a moment.
                </LemonBanner>
            ) : events?.length === 0 ? (
                <PlatformAlertDrawerEmptyState title="Nothing has happened yet">
                    Each change of state shows here.
                    {configuration.last_checked_at === null && configuration.next_check_at ? (
                        <>
                            {' '}
                            The first check runs at <OptionalTimeLabel time={configuration.next_check_at} fallback="" />
                            .
                        </>
                    ) : null}
                </PlatformAlertDrawerEmptyState>
            ) : (
                <LemonTable
                    dataSource={rows}
                    columns={columns}
                    loading={eventsLoading || events === null}
                    rowKey={(event) => `${event.occurred_at}-${event.grouping_key}-${event.kind}`}
                    size="small"
                    data-attr="platform-alert-drawer-history"
                />
            )}
        </PlatformAlertDrawerSection>
    )
}
