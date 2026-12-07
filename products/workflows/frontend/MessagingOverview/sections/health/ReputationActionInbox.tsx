import clsx from 'clsx'
import { useActions, useValues } from 'kea'

import { IconArrowRight, IconCheckCircle, IconInfo, IconWarning } from '@posthog/icons'
import { LemonButton, LemonSkeleton, LemonTag } from '@posthog/lemon-ui'

import { supportLogic } from 'lib/components/Support/supportLogic'

import type {
    ReputationAction,
    ReputationCta,
    ReputationSeverity,
} from '../../../Workflows/Reputation/reputationActions'
import { workflowsReputationLogic } from '../../../Workflows/Reputation/workflowsReputationLogic'
import { messagingDrawerLogic } from '../../drawer/messagingDrawerLogic'
import { messagingOverviewLogic } from '../../messagingOverviewLogic'
import { healthReputationLogic } from './healthReputationLogic'

const SEVERITY: Record<ReputationSeverity, { label: string; tag: 'danger' | 'warning' | 'muted'; icon: JSX.Element }> =
    {
        critical: { label: 'Fix now', tag: 'danger', icon: <IconWarning className="text-lg text-danger" /> },
        warning: { label: 'Fix soon', tag: 'warning', icon: <IconWarning className="text-lg text-warning" /> },
        info: { label: 'Worth a look', tag: 'muted', icon: <IconInfo className="text-lg text-secondary" /> },
    }

function useRunCta(): (cta: ReputationCta) => void {
    const { openPeek } = useActions(messagingDrawerLogic)
    const { setSection } = useActions(messagingOverviewLogic)
    const { requestSendingTierIncrease } = useActions(workflowsReputationLogic)
    const { openSupportForm } = useActions(supportLogic)
    return (cta) => {
        switch (cta.kind) {
            case 'workflow':
                return openPeek({ kind: 'workflow', id: cta.workflowId }, cta.name || null)
            case 'channels':
                return setSection('channels')
            case 'suppression':
                return setSection('audience', 'suppression')
            case 'topics':
                return setSection('audience', 'topics')
            case 'tier_increase':
                return requestSendingTierIncrease(cta.allowance)
            case 'support':
                return openSupportForm({ kind: 'support', isEmailFormOpen: true })
        }
    }
}

function ActionRow({ action, onCta }: { action: ReputationAction; onCta: (cta: ReputationCta) => void }): JSX.Element {
    const severity = SEVERITY[action.severity]
    return (
        <li
            className={clsx(
                'flex items-start gap-3 rounded-md border px-3 py-2.5',
                action.severity === 'critical' && 'border-danger bg-danger-highlight',
                action.severity === 'warning' && 'border-warning bg-warning-highlight'
            )}
            data-attr="messaging-hub-reputation-action"
        >
            <span className="mt-0.5 shrink-0">{severity.icon}</span>
            <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                <div className="flex min-w-0 items-center gap-2">
                    <span
                        className={clsx('truncate text-sm font-semibold', action.private && 'ph-no-capture')}
                        title={action.title}
                    >
                        {action.title}
                    </span>
                    <LemonTag size="small" type={severity.tag}>
                        {severity.label}
                    </LemonTag>
                </div>
                <span className={clsx('text-xs text-secondary', action.private && 'ph-no-capture')}>
                    {action.detail}
                </span>
            </div>
            {action.cta && (
                <LemonButton
                    size="small"
                    type="secondary"
                    sideIcon={<IconArrowRight />}
                    onClick={() => action.cta && onCta(action.cta)}
                    className="shrink-0"
                    data-attr={`messaging-hub-reputation-cta-${action.cta.kind}`}
                >
                    {action.cta.label}
                </LemonButton>
            )}
        </li>
    )
}

/** What to fix for sending health, most urgent first. */
export function ReputationActionInbox(): JSX.Element {
    const { reputationResponse, reputationResponseLoading, reputationFailed } = useValues(workflowsReputationLogic)
    const { reputationActions, reputationContext, projectStatusPending, projectStatusUnavailable } =
        useValues(healthReputationLogic)
    const { loadReputation } = useActions(workflowsReputationLogic)
    const runCta = useRunCta()

    const noEmail =
        !reputationContext.reputation && reputationContext.workflows.length === 0 && reputationContext.isps.length === 0

    return (
        <section
            className="flex min-w-0 flex-col gap-2 rounded-lg border bg-surface-primary p-4"
            data-attr="messaging-hub-reputation-inbox"
        >
            <div className="flex items-center gap-2">
                <h3 className="m-0 text-sm font-semibold">What to fix</h3>
                {reputationActions.length > 0 && !projectStatusPending && !projectStatusUnavailable && (
                    <LemonTag size="small" type="warning">
                        {reputationActions.length}
                    </LemonTag>
                )}
            </div>
            {(reputationResponse === null && reputationResponseLoading) || projectStatusPending ? (
                <div className="flex flex-col gap-2">
                    <LemonSkeleton className="h-12 w-full" />
                    <LemonSkeleton className="h-12 w-full" />
                </div>
            ) : (reputationFailed && reputationResponse === null) || projectStatusUnavailable ? (
                <div className="flex flex-col items-start gap-2 text-sm text-secondary">
                    Couldn't load sending health.
                    <LemonButton
                        size="small"
                        type="secondary"
                        onClick={loadReputation}
                        data-attr="messaging-hub-reputation-retry"
                    >
                        Try again
                    </LemonButton>
                </div>
            ) : reputationActions.length === 0 ? (
                <div className="flex flex-col items-center gap-2 py-6 text-center text-secondary">
                    <IconCheckCircle className="text-3xl text-success" />
                    <span className="text-sm">
                        {noEmail
                            ? 'No email sent in the last 30 days, so there is nothing to judge yet.'
                            : 'Nothing to fix. Bounce and spam complaint rates are within their limits.'}
                    </span>
                </div>
            ) : (
                <ul className="m-0 flex list-none flex-col gap-1.5 p-0">
                    {reputationActions.map((action) => (
                        <ActionRow key={action.id} action={action} onCta={runCta} />
                    ))}
                </ul>
            )}
        </section>
    )
}
