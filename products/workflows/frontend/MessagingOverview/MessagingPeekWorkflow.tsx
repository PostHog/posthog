import { useValues } from 'kea'

import { LemonBanner, LemonSkeleton, LemonTag } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'
import { humanFriendlyNumber } from 'lib/utils/numbers'

import { messagingPeekLogic } from './messagingPeekLogic'

export function MessagingPeekWorkflow(): JSX.Element {
    const { workflow, workflowLoading, inFlight } = useValues(messagingPeekLogic)

    if (!workflow) {
        return workflowLoading ? (
            <LemonSkeleton className="h-40" />
        ) : (
            <LemonBanner type="error">Couldn't load this workflow. Open it in the editor to see its steps.</LemonBanner>
        )
    }

    const byAction = inFlight?.by_action ?? {}
    const steps = workflow.actions.filter((action) => action.type !== 'trigger')

    return (
        <div className="flex flex-col gap-3" data-attr="messaging-overview-peek-workflow">
            <div className="flex flex-wrap gap-x-6 gap-y-1 text-sm">
                <span className="text-secondary">{`Version ${workflow.version}`}</span>
                <span className="text-secondary">
                    {inFlight?.count === null || inFlight === null
                        ? 'People in flight unknown'
                        : `${humanFriendlyNumber(inFlight.count)} people in flight`}
                </span>
                {workflow.last_run && (
                    <span className="flex items-center gap-1 text-secondary">
                        <span>Last run</span>
                        <TZLabel time={workflow.last_run.ran_at} />
                    </span>
                )}
            </div>
            {workflow.warnings.length > 0 && (
                <LemonBanner type="warning">
                    {workflow.warnings.length === 1
                        ? 'This workflow has a warning. Open it in the editor to fix it.'
                        : `This workflow has ${workflow.warnings.length} warnings. Open it in the editor to fix them.`}
                </LemonBanner>
            )}
            <ol className="m-0 flex list-none flex-col gap-1.5 p-0">
                {steps.map((action, index) => (
                    <li key={action.id} className="flex items-center gap-3 rounded border px-3 py-2">
                        <span className="w-5 text-right text-xs text-tertiary tabular-nums">{index + 1}</span>
                        <div className="flex min-w-0 flex-1 flex-col">
                            <span className="truncate font-medium">{action.name}</span>
                            {action.description && (
                                <span className="truncate text-xs text-secondary">{action.description}</span>
                            )}
                        </div>
                        {(byAction[action.id] ?? 0) > 0 && (
                            <LemonTag size="small" type="highlight">
                                {`${humanFriendlyNumber(byAction[action.id])} waiting here`}
                            </LemonTag>
                        )}
                    </li>
                ))}
            </ol>
        </div>
    )
}
