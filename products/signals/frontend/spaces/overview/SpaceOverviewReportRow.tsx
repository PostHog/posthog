import { IconArrowRight } from '@posthog/icons'
import { Badge, Card, Text } from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'
import { LinkPrimitive } from 'lib/lemon-ui/Link'

import type { SignalReportListApi } from 'products/signals/frontend/generated/api.schemas'

import { useInboxReportDetailUrl } from '../../inbox/utils/inboxReportUrls'
import type { SpaceId } from '../spaceTypes'
import { captureSpaceOverviewItemOpened } from './overviewAnalytics'
import { overviewReportStatusText, overviewReportTitle, reportPriorityBadgeVariant } from './overviewHelpers'

export interface SpaceOverviewReportRowProps {
    spaceId: SpaceId
    report: SignalReportListApi
    timestampField: 'created_at' | 'updated_at'
    section: 'needs_you_report' | 'recent_report'
}

export function SpaceOverviewReportRow({
    spaceId,
    report,
    timestampField,
    section,
}: SpaceOverviewReportRowProps): JSX.Element {
    const reportUrl = useInboxReportDetailUrl()
    const title = overviewReportTitle(report)
    const statusText = overviewReportStatusText(report)
    const timestampLabel = timestampField === 'created_at' ? 'Created' : 'Updated'

    return (
        <Card size="sm" className="p-0">
            <LinkPrimitive
                to={reportUrl(report.id)}
                onClick={() => captureSpaceOverviewItemOpened(spaceId, section)}
                className="flex min-w-0 items-center justify-between gap-3 px-4 py-3 text-card-foreground no-underline transition-colors hover:bg-fill-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
                data-attr={`inbox-space-overview-${section}`}
            >
                <div className="flex min-w-0 flex-1 flex-col gap-1">
                    <div className="flex min-w-0 items-center gap-2">
                        {report.priority && (
                            <Badge variant={reportPriorityBadgeVariant(report.priority)} className="shrink-0">
                                {report.priority}
                            </Badge>
                        )}
                        <Text
                            size="sm"
                            weight="medium"
                            render={<span className="min-w-0 truncate text-card-foreground" />}
                        >
                            {title}
                        </Text>
                    </div>
                    <Text
                        size="xs"
                        variant="muted"
                        render={<div className="m-0 flex min-w-0 flex-wrap items-center gap-x-1.5 gap-y-0.5" />}
                    >
                        <span>{statusText}</span>
                        <span aria-hidden>·</span>
                        <span className="inline-flex items-center gap-1 whitespace-nowrap">
                            <span>{timestampLabel}</span>
                            <TZLabel time={report[timestampField]} />
                        </span>
                    </Text>
                </div>
                <IconArrowRight className="size-4 shrink-0 text-muted-foreground" aria-hidden />
            </LinkPrimitive>
        </Card>
    )
}
