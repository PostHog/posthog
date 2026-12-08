import { useActions, useValues } from 'kea'

import { LemonBanner } from '@posthog/lemon-ui'

import { workflowLogic } from '../../Workflows/workflowLogic'

export function TransactionalPushWorkflowTab({
    hogFlowId,
    children,
}: {
    hogFlowId: string
    children: JSX.Element
}): JSX.Element {
    const { originalWorkflow, workflowLoading } = useValues(workflowLogic({ id: hogFlowId }))
    const { loadWorkflow } = useActions(workflowLogic({ id: hogFlowId }))

    if (!originalWorkflow && !workflowLoading) {
        return (
            <LemonBanner
                type="error"
                action={{
                    children: 'Try again',
                    onClick: () => loadWorkflow(),
                    'data-attr': 'transactional-push-workflow-retry',
                }}
            >
                This push notification's metrics and sends couldn't load. Check your connection and try again.
            </LemonBanner>
        )
    }
    return children
}
