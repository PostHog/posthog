import { useValues } from 'kea'
import { useMemo } from 'react'

import { IconArrowRight } from '@posthog/icons'

import { dayjs } from 'lib/dayjs'

import { ErrorTrackingIssue } from '~/queries/schema/schema-general'

import { issueQueryOptionsLogic } from 'products/error_tracking/frontend/components/IssueQueryOptions/issueQueryOptionsLogic'
import { errorTrackingVolumeSparklineLogic } from 'products/error_tracking/frontend/components/VolumeSparkline/errorTrackingVolumeSparklineLogic'
import {
    formatCompactVolumeHoverDate,
    formatCompactVolumeHoverOccurrences,
} from 'products/error_tracking/frontend/components/VolumeSparkline/formatCompactVolumeHover'
import { VolumeSparkline } from 'products/error_tracking/frontend/components/VolumeSparkline/VolumeSparkline'
import { applyVolumeSpikeHighlights, useSparklineData } from 'products/error_tracking/frontend/hooks/use-sparkline-data'
import { batchSpikeEventsLogic } from 'products/error_tracking/frontend/logics/batchSpikeEventsLogic'
import { ERROR_TRACKING_LISTING_RESOLUTION } from 'products/error_tracking/frontend/utils'

export function IssueListVolume({ record }: { record: ErrorTrackingIssue }): JSX.Element {
    const sparklineKey = record.id ?? 'issue-unknown'
    const baseData = useSparklineData(record.aggregations, ERROR_TRACKING_LISTING_RESOLUTION)
    const { spikeEventsByIssueId } = useValues(batchSpikeEventsLogic)
    const { orderBy } = useValues(issueQueryOptionsLogic)
    const spikeEvents = record.id ? (spikeEventsByIssueId[record.id] ?? []) : []
    const data = useMemo(() => applyVolumeSpikeHighlights(baseData, spikeEvents), [baseData, spikeEvents])

    const { hoveredDatum, isBarHighlighted } = useValues(errorTrackingVolumeSparklineLogic({ sparklineKey }))

    return (
        <div className="flex w-full min-w-0 justify-center">
            <div className="flex w-56 max-w-full min-w-0 flex-col">
                <div className="h-20 min-h-20 w-full">
                    <VolumeSparkline
                        className="h-full"
                        data={data}
                        layout="compact"
                        xAxis="minimal"
                        sparklineKey={sparklineKey}
                    />
                </div>
                <div className="flex h-4 w-full items-center justify-between gap-1 px-1 text-[10px] leading-none text-muted">
                    {isBarHighlighted && hoveredDatum ? (
                        <>
                            <span className="min-w-0 truncate">{formatCompactVolumeHoverDate(hoveredDatum)}</span>
                            <span className="min-w-0 shrink-0 text-right tabular-nums">
                                {formatCompactVolumeHoverOccurrences(hoveredDatum)}
                            </span>
                        </>
                    ) : (
                        <div className="flex w-full items-center justify-end gap-1">
                            {orderBy === 'first_seen' ? (
                                <>
                                    <span className="truncate">{dayjs(record.first_seen).fromNow()}</span>
                                    <IconArrowRight className="size-2.5 shrink-0" />
                                </>
                            ) : null}
                            {record.last_seen ? (
                                <span className="truncate text-right">{dayjs(record.last_seen).fromNow()}</span>
                            ) : null}
                        </div>
                    )}
                </div>
            </div>
        </div>
    )
}
