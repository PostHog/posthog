import { reportListLogic, sectionListLogicProps } from '../logics/reportListLogic'
import { mountedInboxListRows } from './inboxListRows'

export interface InboxReportQueue {
    position: number
    total: number
    previousId: string | null
    nextId: string | null
}

export function reportQueuePosition(orderedIds: string[], total: number, reportId: string): InboxReportQueue | null {
    const index = orderedIds.indexOf(reportId)
    if (index < 0) {
        return null
    }
    return {
        position: index + 1,
        total: Math.max(total, orderedIds.length),
        previousId: orderedIds[index - 1] ?? null,
        nextId: orderedIds[index + 1] ?? null,
    }
}

/**
 * The report's place in the Reports list, in the order and with the filters the person saw. Null when the
 * list is not mounted or does not hold the report, for example after a cold open from a link.
 */
export function inboxReportQueue(reportId: string): InboxReportQueue | null {
    const listRows = mountedInboxListRows()
    if (!listRows) {
        return null
    }
    const total = listRows.selectedSections.reduce(
        (sum, sectionKey) => sum + (reportListLogic.findMounted(sectionListLogicProps(sectionKey))?.values.count ?? 0),
        0
    )
    return reportQueuePosition(
        listRows.rows.map((row) => row.report.id),
        total,
        reportId
    )
}
