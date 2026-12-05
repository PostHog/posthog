import { LemonBanner } from '@posthog/lemon-ui'

import { GroupingModeEnumApi, PlatformAlertConfigurationApi } from './generated/api.schemas'
import { OptionalTimeLabel } from './OptionalTimeLabel'
import { PlatformAlertCustomSnoozeModal } from './PlatformAlertCustomSnoozeModal'
import { PlatformAlertDrawerEmptyState } from './PlatformAlertDrawerEmptyState'
import { PlatformAlertDrawerSection } from './PlatformAlertDrawerSection'
import { describeOverflow, describeOverflowDetail } from './platformAlertFormat'
import { PlatformAlertGroupsTable } from './PlatformAlertGroupsTable'
import { PlatformAlertStateTimeline } from './PlatformAlertStateTimeline'

export function PlatformAlertDrawerOverview({
    configuration,
}: {
    configuration: PlatformAlertConfigurationApi
}): JSX.Element {
    const overflow = describeOverflow(configuration)
    const groupingKeys = configuration.grouping.keys ?? []
    const groupsBySeries = configuration.grouping.mode === GroupingModeEnumApi.ByAllResultLabels
    const checked = configuration.last_checked_at !== null

    return (
        <div className="flex flex-col gap-4">
            <PlatformAlertDrawerSection title="State, last 24 hours">
                {checked ? (
                    <PlatformAlertStateTimeline timeline={configuration.state_timeline} className="h-6" showAxis />
                ) : (
                    <p className="m-0 text-secondary">
                        No checks yet. The first check runs at{' '}
                        <OptionalTimeLabel time={configuration.next_check_at} fallback="the next scheduled time" />.
                    </p>
                )}
            </PlatformAlertDrawerSection>
            <PlatformAlertDrawerSection
                title={
                    groupingKeys.length
                        ? `Groups by ${groupingKeys.join(', ')}`
                        : groupsBySeries
                          ? 'Groups by every label'
                          : 'Groups'
                }
            >
                {overflow && (
                    <LemonBanner type="warning" className="mb-2">
                        <p className="m-0 font-semibold">{overflow}</p>
                        <p className="m-0">{describeOverflowDetail(configuration)}</p>
                    </LemonBanner>
                )}
                {configuration.alerts.length ? (
                    <PlatformAlertGroupsTable alerts={configuration.alerts} groupingKeys={groupingKeys} />
                ) : (
                    <PlatformAlertDrawerEmptyState title="No groups yet">
                        {groupingKeys.length
                            ? 'Its first check makes one group for each value it finds.'
                            : groupsBySeries
                              ? 'Its first check makes one group for each distinct set of labels it finds.'
                              : 'This alert is not grouped, so its first check makes one group. Group by a label to get one group for each value, such as each service.'}
                    </PlatformAlertDrawerEmptyState>
                )}
                <PlatformAlertCustomSnoozeModal />
            </PlatformAlertDrawerSection>
        </div>
    )
}
