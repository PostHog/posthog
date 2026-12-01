import { useValues } from 'kea'

import { HogInvocations } from 'scenes/hog-functions/invocations/HogInvocations'

import { renderWorkflowLogMessage } from './logs/log-utils'
import { WorkflowBatchInvocations } from './WorkflowBatchInvocations'
import { workflowLogic } from './workflowLogic'

export function WorkflowInvocations({
    id,
    linkSteps,
    rerunDisabledReason,
}: {
    id: string
    linkSteps?: boolean
    rerunDisabledReason?: string
}): JSX.Element | null {
    const { workflow } = useValues(workflowLogic)

    if (workflow?.trigger?.type === 'batch') {
        return <WorkflowBatchInvocations id={id} />
    }

    return (
        <HogInvocations
            id={id}
            functionKind="hog_flow"
            rerunDisabledReason={rerunDisabledReason}
            renderLogMessage={workflow ? (m) => renderWorkflowLogMessage(workflow, m, { linkSteps }) : undefined}
        />
    )
}
