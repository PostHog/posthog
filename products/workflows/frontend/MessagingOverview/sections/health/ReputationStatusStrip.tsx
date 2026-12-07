import clsx from 'clsx'
import { useValues } from 'kea'

import { LemonSkeleton, Tooltip } from '@posthog/lemon-ui'

import { humanFriendlyNumber } from 'lib/utils/numbers'

import { ReputationStatus, reputationStatus } from '../../../Workflows/Reputation/reputationActions'
import { WINDOW_TOOLTIP, formatRate } from '../../../Workflows/Reputation/reputationFormat'
import { workflowsReputationLogic } from '../../../Workflows/Reputation/workflowsReputationLogic'

const STATUS_COPY: Record<ReputationStatus, { label: string; detail: string; className: string }> = {
    paused: { label: 'Paused', detail: 'Email sending is paused for this project.', className: 'text-danger' },
    at_risk: {
        label: 'At risk',
        detail: 'Something needs fixing now to keep email flowing.',
        className: 'text-danger',
    },
    watch: { label: 'Watch', detail: 'A few things are worth fixing soon.', className: 'text-warning' },
    healthy: { label: 'Healthy', detail: 'Rates are within their limits.', className: 'text-success' },
    no_email: { label: 'No email yet', detail: 'Rates show once workflows send email.', className: 'text-secondary' },
}

function Metric({ label, value, help }: { label: string; value: string; help: string }): JSX.Element {
    return (
        <Tooltip title={help}>
            <div className="flex min-w-0 flex-col">
                <span className="truncate text-xs text-secondary">{label}</span>
                <span className="text-base font-semibold tabular-nums">{value}</span>
            </div>
        </Tooltip>
    )
}

/** The project's sending health in one line, from the same reputation response the page reads. */
export function ReputationStatusStrip(): JSX.Element {
    const { reputationContext, reputationActions, reputationResponse, reputationResponseLoading } =
        useValues(workflowsReputationLogic)

    if (reputationResponse === null && reputationResponseLoading) {
        return <LemonSkeleton className="h-16 w-full" />
    }
    const status = STATUS_COPY[reputationStatus(reputationContext, reputationActions)]
    const reputation = reputationContext.reputation

    return (
        <section
            className="flex flex-wrap items-center gap-x-8 gap-y-3 rounded-lg border bg-surface-primary px-4 py-3"
            data-attr="messaging-hub-reputation-status"
        >
            <div className="flex min-w-48 flex-col">
                <span className="text-xs text-secondary">Sending health</span>
                <span className={clsx('text-lg font-semibold', status.className)}>{status.label}</span>
                <span className="text-xs text-tertiary">{status.detail}</span>
            </div>
            {reputation && (
                <>
                    <Metric
                        label="Bounce rate"
                        value={formatRate(reputation.bounce_rate)}
                        help={`Hard bounces divided by emails sent. ${WINDOW_TOOLTIP}`}
                    />
                    <Metric
                        label="Spam complaint rate"
                        value={formatRate(reputation.complaint_rate)}
                        help={`Spam complaints divided by emails sent. ${WINDOW_TOOLTIP}`}
                    />
                    <Metric
                        label="Emails sent (last 30 days)"
                        value={humanFriendlyNumber(reputation.emails_sent)}
                        help={WINDOW_TOOLTIP}
                    />
                </>
            )}
        </section>
    )
}
