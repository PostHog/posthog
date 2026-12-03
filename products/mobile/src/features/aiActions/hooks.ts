import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useIsFocused } from 'expo-router'
import { useMemo } from 'react'

import { ApiError } from '@/api/client'
import { fetchReportTaskActions, type ReportTaskActionRunApi, reportKeys, runReportTaskAction } from '@/api/reports'
import { useProjectScope } from '@/auth/useProjectScope'
import { useDataMode, useDemoMode } from '@/demo/demoMode'
import { demoReportTaskActions } from '@/demo/reportActions'
import { useAiApproval } from '@/features/ai/aiApproval'
import { useAppActive } from '@/features/handoff/useTaskRun'
import { REPORT_POLL_INTERVAL_MS } from '@/features/report/hooks'
import { apiErrorKind } from '@/features/report/reportAnalytics'
import { track } from '@/lib/analytics'
import { actionErrorMessage } from '@/lib/errors'

import { type ReportAiAction, reportActionRequest, reportAiActions } from './model'

export interface StartedAiAction {
    taskId: string
    runId?: string
}

/** The agent actions the report offers now. Poll while the report is visible and refresh on return. */
export function useReportAiActions(reportId: string, enabled: boolean): ReportAiAction[] {
    const scope = useProjectScope()
    const mode = useDataMode()
    const focused = useIsFocused()
    const appActive = useAppActive()
    const query = useQuery({
        queryKey: reportKeys.taskActions(scope, reportId),
        queryFn: ({ signal }) => fetchReportTaskActions(scope, reportId, signal),
        enabled: enabled && focused && appActive && mode === 'live' && !!scope,
        retry: false,
        refetchInterval: REPORT_POLL_INTERVAL_MS,
        staleTime: 0,
    })
    const results = mode === 'demo' ? demoReportTaskActions(reportId) : query.data?.results
    return useMemo(() => (enabled && results ? reportAiActions(results) : []), [enabled, results])
}

function failureReason(error: unknown): string {
    return error instanceof ApiError && error.code ? error.code : apiErrorKind(error)
}

/**
 * Starts the action and returns its task, even if the first run fails. Resolves to undefined when the person
 * did not approve AI processing. Rejects with copy for the sheet when task creation fails.
 */
export function useStartReportAiAction(
    reportId: string
): (action: ReportAiAction, message: string) => Promise<StartedAiAction | undefined> {
    const mode = useDataMode()
    const demoStart = useDemoMode((state) => state.startAiAction)
    const queryClient = useQueryClient()
    const scope = useProjectScope()
    const approval = useAiApproval('handoff', reportId, scope?.projectId ?? null)

    return async (action, message) => {
        if (mode === 'demo') {
            demoStart(reportId, message.trim() === action.text ? action.label : message.trim())
            return undefined
        }
        if (!(await approval.request()) || approval.signal.aborted) {
            return undefined
        }
        let started: ReportTaskActionRunApi
        try {
            started = await runReportTaskAction(scope, reportId, reportActionRequest(action, message), approval.signal)
        } catch (error) {
            track('mobile_report_ai_action_failed', {
                report_id: reportId,
                kind: action.kind,
                reason: failureReason(error),
            })
            throw new Error(actionErrorMessage(error))
        }
        void queryClient.invalidateQueries({ queryKey: reportKeys.report(scope, reportId) })
        void queryClient.invalidateQueries({ queryKey: reportKeys.inbox(scope) })
        // Open the task for recovery instead of asking the user to create another one.
        if (started.run_error) {
            track('mobile_report_ai_action_failed', {
                report_id: reportId,
                kind: action.kind,
                reason: 'run_not_started',
            })
            return { taskId: started.task_id }
        }
        track('mobile_report_ai_action_started', {
            report_id: reportId,
            kind: action.kind,
            task_id: started.task_id,
            run_id: started.run_id,
        })
        return { taskId: started.task_id, ...(started.run_id ? { runId: started.run_id } : {}) }
    }
}
