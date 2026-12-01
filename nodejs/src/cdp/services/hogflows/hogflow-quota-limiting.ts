import { Counter } from 'prom-client'

import { HogFlow, HogFlowAction } from '~/cdp/schema/hogflow'

import { QuotaLimiting } from '../../../common/services/quota-limiting.service'
import { CyclotronJobInvocationHogFlow } from '../../types'
import { HogFunctionMonitoringService } from '../monitoring/hog-function-monitoring.service'
import { WorkflowsActivationReporter } from '../monitoring/workflows-activation-reporter'

export const counterHogFlowQuotaLimited = new Counter({
    name: 'cdp_hog_flow_quota_limited',
    help: 'A hog flow invocation was quota limited',
    labelNames: ['team_id'],
})

export const HOG_FLOW_QUOTA_LIMITED_MESSAGE = 'The project is over its workflow quota'

export interface HogFlowQuotaLimitResult {
    isLimited: boolean
}

function sendsOnlyTransactionalEmail(hogFlow: HogFlow): boolean {
    const emailActions = hogFlow.actions.filter(
        (action): action is Extract<HogFlowAction, { type: 'function_email' }> => action.type === 'function_email'
    )
    return (
        emailActions.length > 0 &&
        emailActions.every((action) => action.config?.message_category_type === 'transactional')
    )
}

export async function checkHogFlowQuotaLimits(
    hogFlow: HogFlow,
    teamId: number,
    quotaLimiting: QuotaLimiting
): Promise<HogFlowQuotaLimitResult> {
    const billableActionTypes = Array.isArray(hogFlow.billable_action_types) ? hogFlow.billable_action_types : []

    if (billableActionTypes.length === 0) {
        return { isLimited: false }
    }

    const [isEmailQuotaLimited, isDestinationQuotaLimited] = await Promise.all([
        quotaLimiting.isTeamQuotaLimited(teamId, 'workflow_emails'),
        quotaLimiting.isTeamQuotaLimited(teamId, 'workflow_destinations_dispatched'),
    ])

    if (
        isEmailQuotaLimited &&
        billableActionTypes.includes('function_email') &&
        !sendsOnlyTransactionalEmail(hogFlow)
    ) {
        return { isLimited: true }
    }

    if (
        isDestinationQuotaLimited &&
        (billableActionTypes.includes('function') || billableActionTypes.includes('function_push'))
    ) {
        return { isLimited: true }
    }

    return { isLimited: false }
}

export interface HogFlowQuotaLimitingContext {
    quotaLimiting: QuotaLimiting
    hogFunctionMonitoringService: HogFunctionMonitoringService
    workflowsActivationReporter: Pick<WorkflowsActivationReporter, 'report'>
}

function sendsEmail(hogFlow: HogFlow): boolean {
    return Array.isArray(hogFlow.billable_action_types) && hogFlow.billable_action_types.includes('function_email')
}

export async function shouldBlockHogFlowDueToQuota(
    item: Pick<CyclotronJobInvocationHogFlow, 'teamId' | 'functionId' | 'hogFlow'>,
    context: HogFlowQuotaLimitingContext
): Promise<boolean> {
    const quotaLimitResult = await checkHogFlowQuotaLimits(item.hogFlow, item.teamId, context.quotaLimiting)

    if (quotaLimitResult.isLimited) {
        counterHogFlowQuotaLimited.labels({ team_id: item.teamId }).inc()

        context.hogFunctionMonitoringService.queueAppMetric(
            {
                team_id: item.teamId,
                app_source_id: item.functionId,
                metric_kind: 'failure',
                metric_name: 'quota_limited',
                count: 1,
                app_source_version: { id: item.hogFlow.id, version: item.hogFlow.version },
            },
            'hog_flow'
        )
        if (sendsEmail(item.hogFlow)) {
            void context.workflowsActivationReporter.report(item.teamId, 'workflows send blocked', {
                reason: 'quota_limited',
                channel: 'email',
                workflow_id: item.functionId,
            })
        }
        return true
    }

    return false
}
