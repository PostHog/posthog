import type { MinimalAppMetric } from '../types'

export const PUSH_NOTIFICATION_OPENED_EVENT = '$push_notification_opened'

export function buildPushOpenedMetric(
    properties: Record<string, unknown>,
    teamId: number,
    hogFlow: { id: string; team_id: number } | null
): MinimalAppMetric | null {
    const workflowId = properties['$notification_workflow_id']
    if (typeof workflowId !== 'string') {
        return null
    }
    if (!hogFlow || hogFlow.team_id !== teamId) {
        return null
    }
    const parentRunId = properties['$notification_parent_run_id']
    const actionId = properties['$notification_action_id']
    const invocationId = properties['$notification_invocation_id']
    return {
        team_id: hogFlow.team_id,
        app_source_id: typeof parentRunId === 'string' && parentRunId ? parentRunId : workflowId,
        instance_id:
            typeof actionId === 'string' && actionId
                ? actionId
                : typeof invocationId === 'string' && invocationId
                  ? invocationId
                  : undefined,
        metric_name: 'push_opened',
        metric_kind: 'push',
        count: 1,
    }
}
