import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useMemo } from 'react'

import { ApiError } from '@/api/client'
import { fetchReportTaskActions, type ReportTaskActionRunApi, reportKeys, runReportTaskAction } from '@/api/reports'
import { useProjectScope } from '@/auth/useProjectScope'
import { useDataMode, useDemoMode } from '@/demo/demoMode'
import { demoReportTaskActions } from '@/demo/reportActions'
import { useAiApproval } from '@/features/ai/aiApproval'
import { apiErrorKind } from '@/features/report/reportAnalytics'
import { track } from '@/lib/analytics'
import { actionErrorMessage } from '@/lib/errors'

import { type ReportAiAction, reportAiActions } from './model'

export interface StartedAiAction {
    taskId: string
    runId?: string
}

/** The agent actions the report offers now. Empty while they load, after a failure, and when `enabled` is false. */
export function useReportAiActions(reportId: string, enabled: boolean): ReportAiAction[] {
    const scope = useProjectScope()
    const mode = useDataMode()
    const query = useQuery({
        queryKey: reportKeys.taskActions(scope, reportId),
        queryFn: ({ signal }) => fetchReportTaskActions(scope, reportId, signal),
        enabled: enabled && mode === 'live' && !!scope,
        retry: false,
        staleTime: 30_000,
    })
    const results = mode === 'demo' ? demoReportTaskActions(reportId) : query.data?.results
    return useMemo(() => (enabled && results ? reportAiActions(results) : []), [enabled, results])
}

function failureReason(error: unknown): string {
    return error instanceof ApiError && error.code ? error.code : apiErrorKind(error)
}

/**
 * Starts the action's background run. Resolves to the started run, or to undefined when the person did not
 * approve AI processing. Rejects with copy for the sheet.
 */
export function useStartReportAiAction(
    reportId: string
): (action: ReportAiAction) => Promise<StartedAiAction | undefined> {
    const mode = useDataMode()
    const demoStart = useDemoMode((state) => state.startAiAction)
    const queryClient = useQueryClient()
    const scope = useProjectScope()
    const approval = useAiApproval('handoff', reportId, scope?.projectId ?? null)

    return async (action) => {
        if (mode === 'demo') {
            demoStart(reportId, action.label)
            return undefined
        }
        if (!(await approval.request()) || approval.signal.aborted) {
            return undefined
        }
        let started: ReportTaskActionRunApi
        try {
            started = await runReportTaskAction(
                scope,
                reportId,
                {
                    action: action.kind,
                    ...(action.suggestedPromptIndex !== undefined
                        ? { suggested_prompt_index: action.suggestedPromptIndex }
                        : {}),
                },
                approval.signal
            )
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
        // The task exists even when its run did not start, and the server's reason is user-facing.
        if (started.run_error) {
            track('mobile_report_ai_action_failed', {
                report_id: reportId,
                kind: action.kind,
                reason: 'run_not_started',
            })
            throw new Error(started.run_error)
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
