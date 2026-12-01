import { useValues } from 'kea'

import type { SignalReportListApi } from 'products/signals/frontend/generated/api.schemas'
import { inboxReportDetailUrl } from 'products/signals/frontend/inbox/utils/inboxReportUrls'
import { monitoringRowStatus } from 'products/signals/frontend/inbox/utils/monitoringTimeline'

import { todayLogic } from './todayLogic'
import { type TodayRowTone, TodayRow } from './TodayRow'
import { MONITORING_ICON } from './todayRowIcons'

function statusTone(type: ReturnType<typeof monitoringRowStatus>['type']): TodayRowTone {
    if (type === 'danger' || type === 'warning') {
        return 'risk'
    }
    return type === 'muted' ? 'quiet' : 'neutral'
}

export function TodayMonitoringRow({ report }: { report: SignalReportListApi }): JSX.Element {
    const { now } = useValues(todayLogic)
    const status = monitoringRowStatus(report, now)
    return (
        <TodayRow
            tone={statusTone(status.type)}
            icon={MONITORING_ICON}
            title={report.title || 'Untitled fix'}
            label={status.label}
            facts={['Fix being monitored']}
            reason={status.description}
            to={inboxReportDetailUrl(report.id)}
            dataAttr="today-monitoring-row"
        />
    )
}
