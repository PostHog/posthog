import type { Schemas } from '@/api/generated'
import type { ToolHooks } from '@/tools/tool-hooks'
import type { Context } from '@/tools/types'

export const INBOX_REPORTS_TIMEOUT_MS = 2000
export const INBOX_REPORTS_NOTE =
    'These Self-driving inbox reports reference this issue. Before you investigate or fix the error yourself, read each one with inbox-reports-retrieve: a report can already hold the research, a likely cause, or a pull request for this error. A reference does not prove that a report’s pull request fixes this issue.'

interface IssueReadParams {
    issueId: string
    offset?: number | undefined
}

function isRecord(value: unknown): value is Record<string, unknown> {
    return typeof value === 'object' && value !== null && !Array.isArray(value)
}

async function withinTimeout<T>(promise: Promise<T>, timeoutMs: number): Promise<T> {
    let timer: ReturnType<typeof setTimeout> | undefined
    const timeout = new Promise<never>((_resolve, reject) => {
        timer = setTimeout(() => reject(new Error(`Timed out after ${timeoutMs}ms`)), timeoutMs)
    })
    try {
        return await Promise.race([promise, timeout])
    } finally {
        clearTimeout(timer)
    }
}

async function fetchReportIds(context: Context, issueId: string): Promise<string[]> {
    const projectId = await context.stateManager.getProjectId()
    const response = await context.api.request<Schemas.SignalReportErrorTrackingIssueResponse>({
        method: 'GET',
        path: `/api/projects/${encodeURIComponent(String(projectId))}/signals/reports/for_error_tracking_issue/`,
        query: { issue_id: issueId },
    })
    return response.report_ids
}

/** In the arm that shows the inbox line, adds the inbox reports that reference the issue to an issue read.
 *  The events read adds them to its first page only, so an agent that pages through events looks them up once. */
async function afterResponse(context: Context, params: IssueReadParams, result: unknown): Promise<unknown> {
    if (!context.inboxNudgeShown || !isRecord(result) || (params.offset ?? 0) > 0) {
        return result
    }
    const reportIds = await withinTimeout(fetchReportIds(context, params.issueId), INBOX_REPORTS_TIMEOUT_MS).catch(
        () => []
    )
    if (reportIds.length === 0) {
        return result
    }
    return { ...result, inbox_report_ids: reportIds, inbox_reports_note: INBOX_REPORTS_NOTE }
}

export default { afterResponse } satisfies ToolHooks<IssueReadParams>
