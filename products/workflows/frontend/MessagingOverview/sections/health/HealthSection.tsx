import { useActions, useValues } from 'kea'

import { dayjs } from 'lib/dayjs'

import { EmailMetricsIncidentBanner } from '../../../EmailMetricsIncidentBanner'
import { IspBreakdown } from '../../../Workflows/Reputation/IspBreakdown'
import { WorkflowReputationTable } from '../../../Workflows/Reputation/WorkflowReputationTable'
import { workflowsReputationLogic } from '../../../Workflows/Reputation/workflowsReputationLogic'
import { messagingDrawerLogic } from '../../drawer/messagingDrawerLogic'
import { DomainCheckCard } from './DomainCheckCard'
import { ReputationActionInbox } from './ReputationActionInbox'
import { ReputationStatusStrip } from './ReputationStatusStrip'
import { WarmUpCard } from './WarmUpCard'

export function HealthSection(): JSX.Element {
    const {
        ispSendingHealth,
        ispSharedDomains,
        ispWithheldDomains,
        teamReputation,
        workflowSnapshots,
        reputationResponseLoading,
    } = useValues(workflowsReputationLogic)
    const { openPeek } = useActions(messagingDrawerLogic)

    return (
        <div className="flex flex-col gap-4" data-attr="messaging-hub-health">
            {/* Rates cover a rolling 30 days that ends now. */}
            <EmailMetricsIncidentBanner dateFrom={dayjs().subtract(30, 'day')} />
            <ReputationStatusStrip />
            <div className="grid gap-4 @min-[64rem]/main-content:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
                <ReputationActionInbox />
                <div className="flex min-w-0 flex-col gap-4">
                    <WarmUpCard />
                    <DomainCheckCard />
                </div>
            </div>
            <div className="rounded-lg border bg-surface-primary p-4">
                <IspBreakdown
                    isps={ispSendingHealth}
                    sharedDomains={ispSharedDomains}
                    emailsSent={teamReputation?.emails_sent ?? null}
                />
                {ispWithheldDomains.length > 0 && (
                    <div className="ph-no-capture mt-3 text-xs text-secondary">
                        {`${ispWithheldDomains.join(', ')} ${ispWithheldDomains.length > 1 ? 'are' : 'is'} left out of the provider breakdown. Another project sends from ${ispWithheldDomains.length > 1 ? 'them' : 'it'}, and you do not have access to that project.`}
                    </div>
                )}
                {ispSendingHealth.length === 0 && ispWithheldDomains.length === 0 && (
                    <span className="text-xs text-secondary">
                        No provider breakdown yet. It shows once your verified domains send email.
                    </span>
                )}
            </div>
            <div className="flex flex-col gap-2">
                <h3 className="m-0 text-sm font-semibold">By workflow</h3>
                <WorkflowReputationTable
                    snapshots={workflowSnapshots}
                    loading={reputationResponseLoading}
                    searching={false}
                    onOpenWorkflow={(snapshot) =>
                        openPeek({ kind: 'workflow', id: snapshot.hog_flow_id }, snapshot.hog_flow_name || null)
                    }
                />
            </div>
        </div>
    )
}
