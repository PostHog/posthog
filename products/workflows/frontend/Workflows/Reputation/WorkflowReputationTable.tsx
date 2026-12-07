import { LemonTable, LemonTag, Link, Tooltip } from '@posthog/lemon-ui'

import { humanFriendlyNumber } from 'lib/utils/numbers'
import { urls } from 'scenes/urls'

import type { WorkflowEmailSendingRatesApi } from 'products/workflows/frontend/generated/api.schemas'

import { RateCell } from './RateCell'

export function WorkflowReputationTable({
    snapshots,
    loading,
    searching,
    onOpenWorkflow,
}: {
    snapshots: readonly WorkflowEmailSendingRatesApi[]
    loading: boolean
    searching: boolean
    /** Opens the workflow in place on a plain click. Modifier clicks still follow the link. */
    onOpenWorkflow?: (snapshot: WorkflowEmailSendingRatesApi) => void
}): JSX.Element {
    return (
        <LemonTable
            dataSource={[...snapshots]}
            loading={loading}
            rowKey={(snapshot) => snapshot.hog_flow_id}
            data-attr="workflows-reputation-workflow-table"
            emptyState={
                searching
                    ? 'No sending workflows match your search.'
                    : 'No workflows have sent email in the last 30 days.'
            }
            columns={[
                {
                    title: 'Workflow',
                    key: 'workflow',
                    render: (_, snapshot: WorkflowEmailSendingRatesApi) => (
                        <span className="inline-flex items-center gap-2">
                            <Link
                                to={urls.workflow(snapshot.hog_flow_id, 'workflow')}
                                className="ph-no-capture font-semibold"
                                onClick={(event) => {
                                    if (!onOpenWorkflow || event.metaKey || event.ctrlKey || event.shiftKey) {
                                        return
                                    }
                                    event.preventDefault()
                                    onOpenWorkflow(snapshot)
                                }}
                            >
                                {snapshot.hog_flow_name || snapshot.hog_flow_id}
                            </Link>
                            {/* Without this, a workflow we paused ourselves reads as healthy here,
                                because the rest of this tab reports the provider's verdict only. */}
                            {snapshot.email_sending_paused && (
                                <Tooltip
                                    title={`${snapshot.email_sending_paused_reason} Open the workflow to resume sending.`}
                                >
                                    <LemonTag type="danger" size="small">
                                        Paused
                                    </LemonTag>
                                </Tooltip>
                            )}
                        </span>
                    ),
                },
                {
                    title: 'Bounce rate',
                    key: 'bounce_rate',
                    align: 'right',
                    render: (_, snapshot: WorkflowEmailSendingRatesApi) => (
                        <RateCell rate={snapshot.bounce_rate} kind="bounce" volume={snapshot.emails_sent} />
                    ),
                },
                {
                    title: 'Complaint rate',
                    key: 'complaint_rate',
                    align: 'right',
                    render: (_, snapshot: WorkflowEmailSendingRatesApi) => (
                        <RateCell rate={snapshot.complaint_rate} kind="complaint" volume={snapshot.emails_sent} />
                    ),
                },
                {
                    title: 'Emails sent',
                    key: 'emails_sent',
                    align: 'right',
                    render: (_, snapshot: WorkflowEmailSendingRatesApi) => humanFriendlyNumber(snapshot.emails_sent),
                },
            ]}
        />
    )
}
