import { CyclotronJobInvocationHogFunction, CyclotronJobInvocationResult } from '~/cdp/types'

import { resolveEmailSendingAppSourceVersion } from '../messaging/email-tracking.service'

type HogFlowBillingMetricData = {
    invocation: CyclotronJobInvocationHogFunction
    billingMetricType: 'fetch' | 'email' | 'sms' | 'push'
}

export const trackHogFlowBillableInvocation = (
    result: CyclotronJobInvocationResult,
    data: HogFlowBillingMetricData
) => {
    const appSourceVersion =
        data.billingMetricType === 'email' ? resolveEmailSendingAppSourceVersion(data.invocation) : undefined
    result.metrics.push({
        team_id: data.invocation.teamId,
        app_source_id: data.invocation.functionId,
        instance_id: data.invocation.state.actionId || data.invocation.id,
        metric_kind: data.billingMetricType,
        metric_name: 'billable_invocation',
        count: 1,
        ...(appSourceVersion ? { app_source_version: appSourceVersion } : {}),
    })
}
