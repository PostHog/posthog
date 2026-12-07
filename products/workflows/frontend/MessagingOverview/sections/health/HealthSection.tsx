import { useActions, useValues } from 'kea'

import { LemonBanner, LemonInput } from '@posthog/lemon-ui'

import { dayjs } from 'lib/dayjs'

import { EmailMetricsIncidentBanner } from '../../../EmailMetricsIncidentBanner'
import { IspBreakdown } from '../../../Workflows/Reputation/IspBreakdown'
import { WORKFLOW_LIMIT } from '../../../Workflows/Reputation/reputationFormat'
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
        reputationResponse,
        reputationResponseLoading,
        reputationFailed,
        loadedSearch,
        search,
    } = useValues(workflowsReputationLogic)
    const { setSearch, loadReputation } = useActions(workflowsReputationLogic)
    const { openPeek } = useActions(messagingDrawerLogic)
    const unavailable = reputationFailed && reputationResponse === null
    const searching = !!search.trim()
    // The rows on screen answer another search, so showing them under this one would mislead.
    const searchFailed = reputationFailed && !unavailable && loadedSearch !== search.trim()
    // The server caps a search at the riskiest matches too. Rows that answer another search say nothing about this one.
    const capped =
        !unavailable &&
        !searchFailed &&
        !reputationResponseLoading &&
        loadedSearch === search.trim() &&
        workflowSnapshots.length >= WORKFLOW_LIMIT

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
                {unavailable ? (
                    <span className="text-xs text-secondary">Couldn't load the provider breakdown.</span>
                ) : (
                    <>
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
                    </>
                )}
            </div>
            <div className="flex flex-col gap-2">
                <h3 className="m-0 text-sm font-semibold">By workflow</h3>
                <div className="flex flex-wrap items-center gap-3">
                    <LemonInput
                        type="search"
                        placeholder="Search workflows"
                        value={search}
                        onChange={setSearch}
                        className="max-w-80"
                        data-attr="messaging-hub-health-workflow-search"
                    />
                    {capped && (
                        <span className="text-xs text-secondary" data-attr="messaging-hub-health-workflow-cap">
                            {searching
                                ? `Showing the top ${WORKFLOW_LIMIT} matching workflows by risk. Narrow your search to find others.`
                                : `Showing the top ${WORKFLOW_LIMIT} workflows by risk. Use search to find others.`}
                        </span>
                    )}
                </div>
                {unavailable ? (
                    <span className="text-xs text-secondary">Couldn't load the workflow sending rates.</span>
                ) : searchFailed ? (
                    <LemonBanner
                        type="error"
                        action={{
                            children: 'Try again',
                            onClick: () => loadReputation(),
                            'data-attr': 'messaging-hub-health-search-retry',
                        }}
                    >
                        Couldn't search the workflows.
                    </LemonBanner>
                ) : (
                    <WorkflowReputationTable
                        snapshots={workflowSnapshots}
                        loading={reputationResponseLoading}
                        searching={searching}
                        onOpenWorkflow={(snapshot) =>
                            openPeek({ kind: 'workflow', id: snapshot.hog_flow_id }, snapshot.hog_flow_name || null)
                        }
                    />
                )}
            </div>
        </div>
    )
}
